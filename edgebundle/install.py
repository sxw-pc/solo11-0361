"""Resumable staged copy, persisted verification, and atomic visibility."""
from . import slots
from .catalog import image_tree, lookup_image
from .codec import absent, accepted, canonical, demand, fields, key, row
from .content import describe, describe_tree, differences, full_entries
from .inventory import admit, compare_image, current, head


def stage_row(db, stage):
    return row(db, "SELECT * FROM stages WHERE stage = ?", (stage,), "unknown_stage", stage=stage)


def fence(db, stage):
    state = head(db, stage["site"])
    demand((state["generation"], state["inventory_revision"]) ==
           (stage["generation"], stage["inventory_revision"]), "stage_fence_stale",
           generation=state["generation"], inventory_revision=state["inventory_revision"])
    return state


def start_stage(db, request):
    r = fields(request, "stage", "site", "image")
    stage, site, image = (key(r[k]) for k in ("stage", "site", "image"))
    state = head(db, site)
    observed = current(db, state)
    candidate = lookup_image(db, image)
    absent(db, "SELECT 1 FROM stages WHERE stage = ?", (stage,), "stage_exists")
    absent(db, "SELECT 1 FROM stages WHERE site = ? AND state IN ('writing','failed','verified')",
           (site,), "site_has_open_stage")
    demand(state["active"] != image or any(compare_image(db, observed, image).values()), "already_visible")
    required = admit(db, state, observed, candidate)
    db.execute("INSERT INTO stages VALUES (?, ?, ?, ?, ?, ?, 'writing')",
               (stage, site, image, observed["revision"], state["generation"], required))
    return accepted("stage_opened", stage=stage, generation=state["generation"],
                    inventory_revision=observed["revision"], required_bytes=required)


def copy_files(db, request):
    r = fields(request, "stage", "files")
    stage = stage_row(db, key(r["stage"]))
    demand(stage["state"] in ("writing", "failed"), "stage_not_writable", state=stage["state"])
    fence(db, stage)
    expected = {item["path"]: item for item in image_tree(db, stage["image"])}
    entries = full_entries(r["files"])
    written = []
    for entry in entries:
        p, content = entry["path"], entry["content"]
        demand(p in expected, "path_not_in_candidate", path=p)
        metadata = describe(content)
        demand(metadata["bytes"] <= expected[p]["bytes"], "staged_file_exceeds_reservation", path=p)
        written.append((stage["stage"], p, content, metadata["sha"], metadata["bytes"]))
    db.executemany("""INSERT INTO stage_files VALUES (?, ?, ?, ?, ?)
                      ON CONFLICT(stage, path) DO UPDATE SET content=excluded.content,
                          sha=excluded.sha, bytes=excluded.bytes""", written)
    db.execute("UPDATE stages SET state = 'writing' WHERE stage = ?", (stage["stage"],))
    return accepted("stage_copied", stage=stage["stage"], paths=[entry["path"] for entry in entries])


def verify_stage(db, request):
    stage = stage_row(db, key(fields(request, "stage")["stage"]))
    demand(stage["state"] in ("writing", "failed"), "stage_not_verifiable", state=stage["state"])
    fence(db, stage)
    data = dict(db.execute("SELECT path, content FROM stage_files WHERE stage = ?", (stage["stage"],)))
    observed = describe_tree(data)
    difference = differences(image_tree(db, stage["image"]), observed)
    passed = not any(difference.values())
    attempt, = db.execute("SELECT COALESCE(MAX(attempt), 0) + 1 FROM readbacks WHERE stage = ?",
                          (stage["stage"],)).fetchone()
    db.execute("INSERT INTO readbacks VALUES (?, ?, ?, ?, ?)",
               (stage["stage"], attempt, canonical(observed), canonical(difference), int(passed)))
    db.execute("UPDATE stages SET state = ? WHERE stage = ?",
               ("verified" if passed else "failed", stage["stage"]))
    return {"ok": passed, "code": "stage_verified" if passed else "stage_readback_failed",
            "stage": stage["stage"], "attempt": attempt, **difference}


def switch(db, state, active, fallback, cause):
    generation = state["generation"] + 1
    changed = db.execute("""UPDATE site_heads SET active = ?, fallback = ?, generation = ?,
                            inventory_revision = NULL WHERE site = ? AND generation = ?""",
                         (active, fallback, generation, state["site"], state["generation"]))
    demand(changed.rowcount == 1, "site_generation_conflict")
    db.execute("INSERT INTO activations VALUES (?, ?, ?, ?, ?)",
               (state["site"], generation, active, state["active"], cause))
    return generation


def activate(db, request):
    stage = stage_row(db, key(fields(request, "stage")["stage"]))
    demand(stage["state"] == "verified", "stage_unverified", state=stage["state"])
    state = fence(db, stage)
    # A stage preloaded into the fixed standby slot belongs to a trial boot round.  It can only
    # become active through an executed go-live permit; a plain activation must not bypass the
    # partition, even when every readback passed.
    demand(db.execute("SELECT 1 FROM standby_slots WHERE site = ? AND stage = ?",
                      (stage["site"], stage["stage"])).fetchone() is None,
           "trial_activate_blocked", stage=stage["stage"])
    observed = current(db, state)
    previous = state["active"]
    fallback = state["fallback"]
    if (previous and previous != stage["image"] and not any(compare_image(db, observed, previous).values())
            and slots.matches(db, stage["site"], "active", previous)):
        fallback = previous
    if fallback == stage["image"]:
        fallback = None
    slots.publish(db, stage["site"], stage["stage"], stage["image"], fallback, previous)
    generation = switch(db, state, stage["image"], fallback, stage["stage"])
    db.execute("UPDATE stages SET state = 'activated' WHERE stage = ?", (stage["stage"],))
    return accepted("release_activated", site=stage["site"], image=stage["image"],
                    fallback=fallback, generation=generation)


def discard_stage(db, request):
    stage = stage_row(db, key(fields(request, "stage")["stage"]))
    demand(stage["state"] in ("writing", "failed", "verified"), "stage_not_discardable", state=stage["state"])
    db.execute("UPDATE stages SET state = 'discarded' WHERE stage = ?", (stage["stage"],))
    db.execute("DELETE FROM stage_files WHERE stage = ?", (stage["stage"],))
    return accepted("stage_discarded", stage=stage["stage"], released_bytes=stage["required_bytes"])


HANDLERS = {"start-stage": start_stage, "copy-files": copy_files, "verify-stage": verify_stage,
            "activate": activate, "discard-stage": discard_stage}
