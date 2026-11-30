"""Model physical site slots separately from verified transport images."""
from .catalog import image_tree
from .codec import accepted, choice, demand, fields, key, number, row
from .content import bytes_of, describe_tree, differences, path, tree_bytes, valid_tree


def contents(db, site, role):
    return dict(db.execute("SELECT path, content FROM slot_files WHERE site = ? AND role = ?", (site, role)))


def compare(db, site, role, image):
    return differences(image_tree(db, image), describe_tree(contents(db, site, role)))


def stage_contents(db, stage):
    return dict(db.execute("SELECT path, content FROM stage_files WHERE stage = ?", (stage,)))


def matches(db, site, role, image):
    slot = db.execute("SELECT image FROM live_slots WHERE site = ? AND role = ?", (site, role)).fetchone()
    return bool(slot and slot["image"] == image and not any(compare(db, site, role, image).values()))


def _set(db, site, role, image, data):
    db.execute("DELETE FROM live_slots WHERE site = ? AND role = ?", (site, role))
    if image is not None:
        db.execute("INSERT INTO live_slots(site, role, image) VALUES (?, ?, ?)", (site, role, image))
        db.executemany("INSERT INTO slot_files VALUES (?, ?, ?, ?)",
                       [(site, role, name, value) for name, value in sorted(data.items())])


def publish(db, site, stage, image, fallback, previous):
    new_contents = stage_contents(db, stage)
    discrepancy = differences(image_tree(db, image), describe_tree(new_contents))
    demand(not any(discrepancy.values()), "verified_stage_bytes_changed", **discrepancy)
    if fallback is not None and fallback == previous:
        prior = contents(db, site, "active")
        _set(db, site, "fallback", fallback, prior)
    if fallback is None:
        _set(db, site, "fallback", None, {})
    _set(db, site, "active", image, new_contents)


def restore(db, site, image):
    demand(matches(db, site, "fallback", image), "fallback_bytes_inconsistent")
    data = contents(db, site, "fallback")
    _set(db, site, "active", image, data)
    _set(db, site, "fallback", None, {})


def standby_contents(db, site):
    return dict(db.execute("SELECT path, content FROM standby_files WHERE site = ?", (site,)))


def activate_standby(db, site, image, fallback, previous):
    # Publish the physical standby bytes into the active role, retiring the previous active
    # content to the fallback slot exactly like a staged activation does.
    new_contents = standby_contents(db, site)
    discrepancy = differences(image_tree(db, image), describe_tree(new_contents))
    demand(not any(discrepancy.values()), "standby_bytes_inconsistent", **discrepancy)
    if fallback is not None and fallback == previous:
        _set(db, site, "fallback", fallback, contents(db, site, "active"))
    else:
        _set(db, site, "fallback", None, {})
    _set(db, site, "active", image, new_contents)


def change_file(db, request):
    # This command models a local maintenance write or damage signal on an existing slot.
    r = fields(request, "site", "generation", "role", "expected_write", "path", "content")
    site, generation = key(r["site"]), number(r["generation"], minimum=1)
    role, name = choice(r["role"], "active", "fallback"), path(r["path"])
    expected_write = number(r["expected_write"])
    state = row(db, "SELECT * FROM site_heads JOIN sites USING(site) WHERE site = ?", (site,), "unknown_site")
    demand(generation == state["generation"], "stale_slot_generation", current=state["generation"])
    slot = row(db, "SELECT * FROM live_slots WHERE site = ? AND role = ?", (site, role), "physical_slot_missing")
    demand(slot["observed_revision"] == expected_write, "slot_write_conflict", expected=slot["observed_revision"])
    data = contents(db, site, role)
    if r["content"] is None:
        demand(name in data, "physical_file_missing", path=name)
        del data[name]
    else:
        bytes_of(r["content"])
        data[name] = r["content"]
    valid_tree(data)
    demand(len(data) <= 128, "materialized_tree_too_large")
    other = contents(db, site, "fallback" if role == "active" else "active")
    used = tree_bytes(describe_tree(data)) + tree_bytes(describe_tree(other))
    outstanding = db.execute("""SELECT m.bytes FROM stages s JOIN materializations m ON m.image = s.image
                                 WHERE s.site = ? AND s.state IN ('writing','failed','verified')""", (site,)).fetchone()
    reserved = outstanding[0] if outstanding else 0
    demand(used + reserved <= state["quota"], "maintenance_capacity_exceeded", used=used, reserved=reserved)
    _set(db, site, role, slot["image"], data)
    db.execute("UPDATE live_slots SET observed_revision = ? WHERE site = ? AND role = ?",
               (expected_write + 1, site, role))
    db.execute("UPDATE site_heads SET inventory_revision = NULL WHERE site = ?", (site,))
    return accepted("physical_slot_updated", site=site, role=role, write_revision=expected_write + 1,
                    generation=generation, path=name)


HANDLERS = {"change-slot-file": change_file}
