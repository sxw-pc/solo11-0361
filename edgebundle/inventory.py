"""Versioned physical inventory and exact-base site eligibility."""
import json

from . import slots

from .catalog import image_tree, lookup_image
from .codec import absent, accepted, canonical, demand, fields, key, number, row
from .content import describe_tree, differences, fingerprint, manifest, tree_bytes


def head(db, site):
    return row(db, "SELECT * FROM site_heads JOIN sites USING (site) WHERE site = ?", (site,),
               "unknown_site", site=site)


def latest(db, site):
    return db.execute("SELECT * FROM inventories WHERE site = ? ORDER BY revision DESC LIMIT 1", (site,)).fetchone()


def current(db, state):
    item = latest(db, state["site"])
    demand(item is not None and item["generation"] == state["generation"]
           and item["revision"] == state["inventory_revision"],
           "fresh_inventory_required", generation=state["generation"])
    return item


def compare_image(db, observed, image):
    return differences(image_tree(db, image) if image else [], json.loads(observed["observed"]))


def register_site(db, request):
    r = fields(request, "site", "platform", "quota")
    site, platform, quota = key(r["site"]), key(r["platform"]), number(r["quota"], minimum=1)
    absent(db, "SELECT 1 FROM sites WHERE site = ?", (site,), "site_exists")
    db.execute("INSERT INTO sites VALUES (?, ?, ?)", (site, platform, quota))
    db.execute("INSERT INTO site_heads VALUES (?, 0, NULL, NULL, NULL)", (site,))
    return accepted("site_registered", site=site, quota=quota)


def observe_site(db, request):
    r = fields(request, "site", "generation", "revision", "previous", "observed")
    site, revision = key(r["site"]), number(r["revision"], minimum=1)
    previous = number(r["previous"], minimum=1) if r["previous"] is not None else None
    generation = number(r["generation"])
    state = head(db, site)
    demand(generation == state["generation"], "stale_inventory_generation", current=state["generation"])
    last = latest(db, site)
    expected = last["revision"] if last else None
    demand(previous == expected and revision == (expected or 0) + 1,
           "inventory_revision_conflict", expected_previous=expected, expected_revision=(expected or 0) + 1)
    observed = manifest(r["observed"])
    stamp, size = fingerprint(observed), tree_bytes(observed)
    db.execute("INSERT INTO inventories VALUES (?, ?, ?, ?, ?, ?, ?)",
               (site, revision, generation, previous, canonical(observed), stamp, size))
    db.execute("UPDATE site_heads SET inventory_revision = ? WHERE site = ?", (revision, site))
    release_fenced_holds(db, site, generation, revision)
    delta = differences(image_tree(db, state["active"]) if state["active"] else [], observed)
    return accepted("inventory_drift" if any(delta.values()) else "inventory_current",
                    site=site, revision=revision, generation=generation, bytes=size, **delta)


def admit(db, state, observed, image):
    demand(image["platform"] == state["platform"], "platform_mismatch")
    if image["format"] == "delta":
        active = lookup_image(db, state["active"]) if state["active"] else None
        demand(active is not None and active["release"] == image["base"], "site_base_release_mismatch",
               required=image["base"], active=active["release"] if active else None)
        drift = compare_image(db, observed, state["active"])
        demand(not any(drift.values()), "site_base_inventory_mismatch", **drift)
        demand(slots.matches(db, state["site"], "active", state["active"]), "physical_delta_base_mismatch")
    fallback_bytes = tree_bytes(describe_tree(slots.contents(db, state["site"], "fallback")))
    physical_bytes = tree_bytes(describe_tree(slots.contents(db, state["site"], "active")))
    required = max(observed["bytes"], physical_bytes) + fallback_bytes + image["bytes"]
    demand(required <= state["quota"], "staging_capacity_exceeded", required=required, quota=state["quota"])
    return required


def entitlement_lot(db, cartridge):
    return db.execute("SELECT * FROM entitlements WHERE cartridge = ?", (cartridge,)).fetchone()


def reserve_entitlement(db, image):
    """Hold one shared-media entitlement for a newly opened stage.

    Media without a declared ``uses`` cap keep the legacy unlimited behavior.
    A lot whose unspent pool is exhausted refuses before any stage row exists.
    """
    lot = entitlement_lot(db, image["cartridge"])
    if lot is None:
        return "unlimited"
    demand(lot["held"] + lot["consumed"] < lot["total"], "entitlement_exhausted",
           cartridge=image["cartridge"], total=lot["total"], held=lot["held"], consumed=lot["consumed"])
    changed = db.execute("UPDATE entitlements SET held = held + 1 WHERE cartridge = ?",
                         (image["cartridge"],))
    demand(changed.rowcount == 1, "entitlement_exhausted", cartridge=image["cartridge"])
    return "held"


def consume_entitlement(db, stage):
    """Permanently spend the entitlement held by a stage at activation."""
    if stage["entitlement_state"] != "held":
        return
    changed = db.execute("""UPDATE entitlements SET held = held - 1, consumed = consumed + 1
                            WHERE cartridge = (SELECT cartridge FROM materializations WHERE image = ?)""",
                         (stage["image"],))
    demand(changed.rowcount == 1, "entitlement_exhausted")
    db.execute("UPDATE stages SET entitlement_state = 'consumed' WHERE stage = ?", (stage["stage"],))


def release_entitlement(db, stage):
    """Return a held entitlement when a valid preinstall is discarded or fenced."""
    if stage["entitlement_state"] != "held":
        return
    changed = db.execute("""UPDATE entitlements SET held = held - 1
                            WHERE cartridge = (SELECT cartridge FROM materializations WHERE image = ?)""",
                         (stage["image"],))
    demand(changed.rowcount == 1, "entitlement_exhausted")
    db.execute("UPDATE stages SET entitlement_state = 'released' WHERE stage = ?", (stage["stage"],))


def release_fenced_holds(db, site, generation, revision):
    """Every still-open stage fenced by a new inventory observation loses its hold."""
    open_stages = db.execute("""SELECT * FROM stages WHERE site = ?
                                AND state IN ('writing','failed','verified')""", (site,)).fetchall()
    for stage in open_stages:
        if (stage["generation"], stage["inventory_revision"]) != (generation, revision):
            release_entitlement(db, stage)


def available_entitlements(db, cartridge):
    lot = entitlement_lot(db, cartridge)
    return None if lot is None else lot["total"] - lot["held"] - lot["consumed"]


def scan_site(db, request):
    r = fields(request, "site", "generation", "revision", "previous")
    site = key(r["site"])
    observed = describe_tree(slots.contents(db, site, "active"))
    return observe_site(db, {**r, "observed": observed})


HANDLERS = {"register-site": register_site, "observe-site": observe_site, "scan-site": scan_site}
