"""Resumable staged copy, persisted verification, and atomic visibility."""
from . import slots
from .catalog import image_tree, lookup_image
from .codec import (Refusal, absent, accepted, canonical, demand, fields, key, row,
                    sequence, unique)
from .content import describe, describe_tree, differences, full_entries
from .inventory import (admit, available_entitlements, compare_image, consume_entitlement, current,
                        head, release_entitlement, reserve_entitlement)


def stage_row(db, stage):
    return row(db, "SELECT * FROM stages WHERE stage = ?", (stage,), "unknown_stage", stage=stage)


def fence(db, stage):
    state = head(db, stage["site"])
    demand((state["generation"], state["inventory_revision"]) ==
           (stage["generation"], stage["inventory_revision"]), "stage_fence_stale",
           generation=state["generation"], inventory_revision=state["inventory_revision"])
    return state


def probe_option(db, state, observed, candidate):
    """Read-only eligibility probe shared by single-site staging and wave planning."""
    demand(state["active"] != candidate["image"]
           or any(compare_image(db, observed, candidate["image"]).values()), "already_visible")
    return admit(db, state, observed, candidate)


def start_stage(db, request):
    r = fields(request, "stage", "site", "image")
    stage, site, image = (key(r[k]) for k in ("stage", "site", "image"))
    state = head(db, site)
    observed = current(db, state)
    candidate = lookup_image(db, image)
    absent(db, "SELECT 1 FROM stages WHERE stage = ?", (stage,), "stage_exists")
    absent(db, "SELECT 1 FROM stages WHERE site = ? AND state IN ('writing','failed','verified')",
           (site,), "site_has_open_stage")
    required = probe_option(db, state, observed, candidate)
    entitlement_state = reserve_entitlement(db, candidate)
    db.execute("INSERT INTO stages VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (stage, site, image, observed["revision"], state["generation"], required,
                "writing", entitlement_state))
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
    consume_entitlement(db, stage)
    db.execute("UPDATE stages SET state = 'activated' WHERE stage = ?", (stage["stage"],))
    return accepted("release_activated", site=stage["site"], image=stage["image"],
                    fallback=fallback, generation=generation)


def discard_stage(db, request):
    stage = stage_row(db, key(fields(request, "stage")["stage"]))
    demand(stage["state"] in ("writing", "failed", "verified"), "stage_not_discardable", state=stage["state"])
    release_entitlement(db, stage)
    db.execute("UPDATE stages SET state = 'discarded' WHERE stage = ?", (stage["stage"],))
    db.execute("DELETE FROM stage_files WHERE stage = ?", (stage["stage"],))
    return accepted("stage_discarded", stage=stage["stage"], released_bytes=stage["required_bytes"])


HANDLERS = {"start-stage": start_stage, "copy-files": copy_files, "verify-stage": verify_stage,
            "activate": activate, "discard-stage": discard_stage}


def _wave_candidate(db, image_name, release):
    image = lookup_image(db, image_name)
    demand(image["release"] == release, "wave_wrong_release",
           image=image_name, expected=release, actual=image["release"])
    return image


def start_release_wave(db, request):
    """Plan and open the maximum number of site stages under shared media entitlements."""
    r = fields(request, "release", "candidates", "pairs")
    release = key(r["release"])
    row(db, "SELECT 1 FROM releases WHERE release = ?", (release,), "unknown_release", release=release)
    candidate_names = unique([key(name) for name in sequence(r["candidates"], 16, minimum=1)])
    pair_rows = sequence(r["pairs"], 16, minimum=1)
    sites, stage_names = [], []
    for pair in pair_rows:
        fields(pair, "site", "stage")
        sites.append(key(pair["site"]))
        stage_names.append(key(pair["stage"]))
    unique(sites)
    unique(stage_names)
    for stage in stage_names:
        absent(db, "SELECT 1 FROM stages WHERE stage = ?", (stage,), "stage_exists")
    candidates = [_wave_candidate(db, name, release) for name in candidate_names]

    # Eligibility reuses the single-site rules: platform, observed base, physical slot, capacity.
    options = {}
    ineligible = set()
    not_started = []
    for pair in pair_rows:
        site, stage = pair["site"], pair["stage"]
        state = head(db, site)
        open_stage = db.execute("SELECT 1 FROM stages WHERE site = ? AND state IN ('writing','failed','verified')",
                                (site,)).fetchone()
        usable = []
        if open_stage is None:
            try:
                observed = current(db, state)
                for image in candidates:
                    try:
                        required = probe_option(db, state, observed, image)
                    except Refusal:
                        continue
                    usable.append({"image": image["image"], "cartridge": image["cartridge"],
                                   "format": image["format"], "required": required})
            except Refusal:
                usable = []
        if usable:
            options[site] = usable
        else:
            ineligible.add(site)
            not_started.append({"site": site, "stage": stage})

    # One preferred image per cartridge per site; delta media is preferred (keeps full media
    # available for sites that cannot take a delta), then cartridge and image identifiers.
    site_order = sites
    site_options = {}
    preference = {"delta": 0, "full": 1}
    for site in site_order:
        if site not in options:
            continue
        best = {}
        for option in options[site]:
            rank = (preference[option["format"]], option["cartridge"], option["image"])
            if option["cartridge"] not in best or rank < best[option["cartridge"]][0]:
                best[option["cartridge"]] = (rank, option)
        site_options[site] = sorted((item[1] for item in best.values()),
                                    key=lambda option: (preference[option["format"]],
                                                        option["cartridge"], option["image"]))
    cartridges = sorted({option["cartridge"] for option in options_flat(site_options)})
    cap = {}
    for cartridge in cartridges:
        remaining = available_entitlements(db, cartridge)
        cap[cartridge] = len(site_order) if remaining is None else min(len(site_order), remaining)

    assignment = maximum_wave(site_order, site_options, cap)

    started = []
    stage_of = {pair["site"]: pair["stage"] for pair in pair_rows}
    for site in site_order:
        if site not in assignment:
            if site not in ineligible:
                not_started.append({"site": site, "stage": stage_of[site]})
            continue
        option = assignment[site]
        stage = stage_of[site]
        state = head(db, site)
        observed = current(db, state)
        image = lookup_image(db, option["image"])
        entitlement_state = reserve_entitlement(db, image)
        db.execute("INSERT INTO stages VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (stage, site, image["image"], observed["revision"], state["generation"],
                    option["required"], "writing", entitlement_state))
        started.append({"site": site, "stage": stage, "image": image["image"],
                        "cartridge": image["cartridge"], "required_bytes": option["required"],
                        "entitlement_state": entitlement_state})
    order = {site: index for index, site in enumerate(site_order)}
    not_started.sort(key=lambda item: order[item["site"]])
    return accepted("release_wave_opened", release=release, started=started, not_started=not_started)


def options_flat(site_options):
    for option_list in site_options.values():
        yield from option_list


def maximum_wave(site_order, site_options, cap):
    """Capacitated bipartite matching: maximum sites, then a reproducible tie break.

    Each cartridge is one shared pool (capacity = remaining entitlements). Kuhn-style
    augmentation guarantees the largest feasible site count. A lexicographic rerun then
    fixes each site, in submission order, to its highest-ranked media that still admits a
    full-size matching; within a cartridge delta media outranks full media, then identifiers.
    """
    occupant = {cartridge: [] for cartridge in cap}

    def augment(candidate_site, options_for, buckets, seen):
        for option in options_for[candidate_site]:
            cartridge = option["cartridge"]
            if cartridge in seen:
                continue
            seen.add(cartridge)
            if len(buckets[cartridge]) < cap[cartridge]:
                buckets[cartridge].append(candidate_site)
                return True
            for holder in list(buckets[cartridge]):
                if augment(holder, options_for, buckets, seen):
                    buckets[cartridge] = [site for site in buckets[cartridge] if site != holder]
                    buckets[cartridge].append(candidate_site)
                    return True
        return False

    for site in site_order:
        if site in site_options:
            augment(site, site_options, occupant, set())
    chosen = {site for holders in occupant.values() for site in holders}
    target = len(chosen)

    def feasible(locked):
        buckets = {cartridge: [] for cartridge in cap}
        for site, cartridge in locked.items():
            buckets[cartridge].append(site)
        for cartridge, holders in buckets.items():
            if len(holders) > cap[cartridge]:
                return None
            for site in holders:
                if not any(option["cartridge"] == cartridge for option in site_options[site]):
                    return None
        for site in site_order:
            if site not in chosen or site in locked:
                continue
            if not augment(site, site_options, buckets, set()):
                return None
        if sum(len(holders) for holders in buckets.values()) != target:
            return None
        return buckets

    locked = {}
    for site in site_order:
        if site not in chosen:
            continue
        for option in site_options[site]:
            trial = {**locked, site: option["cartridge"]}
            buckets = feasible(trial)
            if buckets is not None:
                locked, occupant = trial, buckets
                break
    assignment = {}
    for cartridge, holders in occupant.items():
        for site in holders:
            option = next(option for option in site_options[site] if option["cartridge"] == cartridge)
            assignment[site] = option
    return assignment


HANDLERS["start-release-wave"] = start_release_wave
