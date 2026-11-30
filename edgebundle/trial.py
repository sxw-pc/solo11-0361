"""Site-side trial boot partition.

The site keeps its own durable SQLite facts.  A verified stage may be preloaded
into the fixed standby slot, started once as a real process from those bytes,
and only switched to active when a control permit matches every persisted fact
of the trial round (same site, original service generation, preloaded bytes,
readback attempt, and a passed trial boot).  A normal activation can never
bypass this partition.
"""
from . import slots
from .catalog import image_tree, lookup_image
from .codec import accepted, canonical, demand, digest, fields, key, row, sequence
from .content import describe_tree, differences, fingerprint, tree_bytes
from .install import stage_row, switch
from .inventory import head
import json


def json_loads(value):
    return json.loads(value)


# --- envelope helpers -------------------------------------------------------

def envelope(msg_type, payload):
    body = {"type": msg_type, "payload": payload}
    return {"message_id": digest([msg_type, payload]), **body, "digest": digest(body)}


def open_envelope(raw):
    demand(isinstance(raw, dict), "expected_message")
    demand(set(raw) == {"message_id", "type", "payload", "digest"}, "malformed_message")
    body = {"type": raw["type"], "payload": raw["payload"]}
    demand(raw["digest"] == digest(body), "message_digest_mismatch")
    demand(raw["message_id"] == digest([raw["type"], raw["payload"]]), "message_id_mismatch")
    return raw["type"], raw["payload"], raw


def attempt_digest(value):
    return digest(value)


# --- site configuration ------------------------------------------------------

def set_image_app(db, request):
    r = fields(request, "image", "service", "requires")
    image, service = key(r["image"]), key(r["service"])
    requires = sorted({key(item) for item in sequence(r["requires"], 16, minimum=1)})
    lookup_image(db, image)
    existing = db.execute("SELECT * FROM image_apps WHERE image = ?", (image,)).fetchone()
    if existing:
        demand((existing["service"], existing["requires"]) == (service, canonical(requires)),
               "image_app_conflict")
        return accepted("image_app_unchanged", image=image, service=service, requires=requires)
    db.execute("INSERT INTO image_apps VALUES (?, ?, ?)", (image, service, canonical(requires)))
    return accepted("image_app_recorded", image=image, service=service, requires=requires)


def equip_site(db, request):
    r = fields(request, "site", "apps")
    site = key(r["site"])
    head(db, site)
    apps = sorted({key(item) for item in sequence(r["apps"], 32)})
    db.execute("INSERT INTO site_capabilities VALUES (?, ?) ON CONFLICT(site) DO UPDATE SET apps=excluded.apps",
               (site, canonical(apps)))
    return accepted("site_equipped", site=site, apps=apps)


def site_apps(db, site):
    row_ = db.execute("SELECT apps FROM site_capabilities WHERE site = ?", (site,)).fetchone()
    return set(json_loads(row_["apps"])) if row_ else set()


# --- fixed standby slot ------------------------------------------------------

def preload_standby(db, request):
    r = fields(request, "site", "stage")
    site, stage_id = key(r["site"]), key(r["stage"])
    state = head(db, site)
    stage = stage_row(db, stage_id)
    demand(stage["site"] == site, "stage_site_mismatch")
    demand(stage["state"] == "verified", "standby_requires_verified_stage", state=stage["state"])
    demand(stage["generation"] == state["generation"], "standby_stage_stale")
    existing = db.execute("SELECT * FROM standby_slots WHERE site = ?", (site,)).fetchone()
    if existing:
        demand((existing["stage"], existing["image"]) == (stage_id, stage["image"]),
               "standby_slot_taken")
        return accepted("standby_preload_unchanged", site=site, image=stage["image"], stage=stage_id)
    data = dict(db.execute("SELECT path, content FROM stage_files WHERE stage = ?", (stage_id,)))
    observed = describe_tree(data)
    discrepancy = differences(image_tree(db, stage["image"]), observed)
    demand(not any(discrepancy.values()), "standby_bytes_inconsistent", **discrepancy)
    db.execute("INSERT INTO standby_slots VALUES (?, ?, ?, ?)",
               (site, stage_id, stage["image"], fingerprint(observed)))
    db.executemany("INSERT INTO standby_files VALUES (?, ?, ?)",
                   [(site, name, value) for name, value in sorted(data.items())])
    return accepted("standby_preloaded", site=site, image=stage["image"], stage=stage_id,
                    tree_hash=fingerprint(observed), files=len(data), bytes=tree_bytes(observed))


def standby_contents(db, site):
    return slots.standby_contents(db, site)


# --- trial round -------------------------------------------------------------

def open_trial(db, request):
    r = fields(request, "round", "site")
    round_id, site = key(r["round"]), key(r["site"])
    existing = db.execute("SELECT * FROM trial_rounds WHERE round_id = ?", (round_id,)).fetchone()
    if existing:
        demand(existing["site"] == site and existing["state"] == "open", "round_not_open")
        return accepted("trial_round_unchanged", round=round_id, site=site,
                        standby_image=existing["standby_image"], readback_attempt=existing["readback_attempt"])
    slot = row(db, "SELECT * FROM standby_slots WHERE site = ?", (site,), "standby_not_preloaded")
    state = head(db, site)
    prior = db.execute("SELECT state FROM trial_rounds WHERE site = ?", (site,)).fetchone()
    demand(prior is None, "site_round_exists", state=prior["state"] if prior else None)
    readback = row(db, """SELECT * FROM readbacks WHERE stage = ? AND passed = 1
                          ORDER BY attempt DESC LIMIT 1""", (slot["stage"],), "no_passing_readback")
    db.execute("INSERT INTO trial_rounds VALUES (?, ?, ?, ?, ?, 'open', NULL)",
               (round_id, site, slot["image"], slot["tree_hash"], readback["attempt"]))
    return accepted("trial_round_opened", round=round_id, site=site, standby_image=slot["image"],
                    readback_attempt=readback["attempt"], generation=state["generation"])


def trial_boot(db, request):
    # Launch a separate process against the physical standby bytes and persist its answer.
    r = fields(request, "round")
    round_id = key(r["round"])
    trial = row(db, "SELECT * FROM trial_rounds WHERE round_id = ?", (round_id,), "unknown_round")
    demand(trial["state"] == "open", "round_not_open", state=trial["state"])
    app = row(db, "SELECT * FROM image_apps WHERE image = ?", (trial["standby_image"],), "image_app_unknown")
    data = standby_contents(db, trial["site"])
    observed = describe_tree(data)
    discrepancy = differences(image_tree(db, trial["standby_image"]), observed)
    byte_ok = not any(discrepancy.values())
    demand(byte_ok, "standby_bytes_inconsistent", **discrepancy)
    demand(fingerprint(observed) == trial["standby_hash"], "standby_hash_mismatch")
    available = site_apps(db, trial["site"])
    missing = sorted(set(json_loads(app["requires"])) - available)
    attempt, = db.execute("SELECT COALESCE(MAX(attempt), 0) + 1 FROM trial_attempts WHERE round_id = ?",
                          (round_id,)).fetchone()
    passed = not missing
    evidence = {"round": round_id, "attempt": attempt, "image": trial["standby_image"],
                "tree_hash": trial["standby_hash"], "readback_attempt": trial["readback_attempt"],
                "service": app["service"], "missing_apps": missing, "passed": passed,
                "observed": observed}
    stamp = attempt_digest(evidence)
    db.execute("INSERT INTO trial_attempts VALUES (?, ?, ?, ?, ?, ?)",
               (round_id, attempt, int(passed), app["service"] if passed else None,
                canonical(missing), stamp))
    if passed:
        db.execute("UPDATE trial_rounds SET evidence_digest = ? WHERE round_id = ?", (stamp, round_id))
    code = "trial_boot_passed" if passed else "trial_boot_failed"
    return {"ok": passed, "code": code, "round": round_id, "attempt": attempt,
            "service": app["service"] if passed else None, "missing_apps": missing,
            "evidence_digest": stamp}


def trial_report(db, round_id):
    trial = row(db, "SELECT * FROM trial_rounds WHERE round_id = ?", (round_id,), "unknown_round")
    passed = row(db, """SELECT * FROM trial_attempts WHERE round_id = ? AND passed = 1
                        ORDER BY attempt DESC LIMIT 1""", (round_id,), "no_passing_trial_boot")
    state = head(db, trial["site"])
    payload = {"site": trial["site"], "round": round_id, "generation": state["generation"],
               "standby_image": trial["standby_image"], "standby_hash": trial["standby_hash"],
               "readback_attempt": trial["readback_attempt"], "attempt": passed["attempt"],
               "service": passed["service"], "evidence_digest": passed["evidence_digest"]}
    return envelope("trial-report", payload)


def send_report(db, request):
    r = fields(request, "round")
    round_id = key(r["round"])
    message = trial_report(db, round_id)
    request_id = "report-" + round_id
    existing = db.execute("SELECT * FROM site_outbox WHERE round_id = ? AND msg_type = 'trial-report'",
                          (round_id,)).fetchone()
    if existing:
        demand(existing["digest"] == message["digest"], "report_changed")
        return accepted("report_already_staged", round=round_id, message_id=message["message_id"],
                        digest=message["digest"])
    db.execute("INSERT INTO site_outbox VALUES (?, 'trial-report', ?, ?, ?, ?)",
               (round_id, message["message_id"], canonical(message["payload"]), message["digest"], request_id))
    return accepted("report_staged", round=round_id, message_id=message["message_id"],
                    digest=message["digest"], payload=message["payload"])


def serve(db, request):
    r = fields(request, "site")
    site = key(r["site"])
    state = head(db, site)
    demand(state["active"] is not None, "no_active_slot")
    app = row(db, "SELECT * FROM image_apps WHERE image = ?", (state["active"],), "image_app_unknown")
    demand(slots.matches(db, site, "active", state["active"]), "active_slot_bytes_inconsistent")
    return accepted("site_serving", site=site, generation=state["generation"],
                    image=state["active"], service=app["service"])


# --- permit application and retention ---------------------------------------

def _apply_switch(db, trial, payload, raw, request_id):
    site = trial["site"]
    state = head(db, site)
    demand(state["generation"] == payload["service_generation"], "permit_generation_stale",
           current=state["generation"])
    demand(payload["standby_image"] == trial["standby_image"], "permit_image_mismatch")
    demand(payload["standby_hash"] == trial["standby_hash"], "permit_hash_mismatch")
    demand(payload["readback_attempt"] == trial["readback_attempt"], "permit_readback_mismatch")
    passed = db.execute("SELECT * FROM trial_attempts WHERE round_id = ? AND passed = 1",
                        (trial["round_id"],)).fetchone()
    demand(passed is not None, "trial_boot_not_passed")
    demand(passed["evidence_digest"] == payload["evidence_digest"]
           and trial["evidence_digest"] == payload["evidence_digest"], "permit_evidence_mismatch")
    data = standby_contents(db, site)
    discrepancy = differences(image_tree(db, trial["standby_image"]), describe_tree(data))
    demand(not any(discrepancy.values()), "standby_bytes_inconsistent", **discrepancy)
    previous = state["active"]
    fallback = previous
    if fallback == trial["standby_image"]:
        fallback = None
    slots.activate_standby(db, site, trial["standby_image"], fallback, previous)
    generation = switch(db, state, trial["standby_image"], fallback, "permit:" + payload["round"])
    db.execute("UPDATE trial_rounds SET state = 'switched' WHERE round_id = ?", (trial["round_id"],))
    receipt_payload = {"site": site, "round": trial["round_id"], "kind": "switch",
                       "generation": generation, "image": trial["standby_image"],
                       "permit_id": raw["message_id"], "evidence_digest": payload["evidence_digest"]}
    receipt = envelope("cutover-receipt", receipt_payload)
    db.execute("INSERT INTO trial_dispositions VALUES (?, ?, 'switch', ?, ?, ?, ?, ?)",
               (site, trial["round_id"], request_id, generation, trial["standby_image"],
                payload["evidence_digest"], receipt["digest"]))
    db.execute("""INSERT INTO site_outbox VALUES (?, 'cutover-receipt', ?, ?, ?, ?)""",
               (trial["round_id"], receipt["message_id"], canonical(receipt["payload"]),
                receipt["digest"], "receipt-" + trial["round_id"]))
    return accepted("trial_switch_applied", site=site, round=trial["round_id"], generation=generation,
                    image=trial["standby_image"], fallback=fallback, receipt_digest=receipt["digest"]), receipt


def _apply_retain(db, trial, payload, raw, request_id):
    site = trial["site"]
    state = head(db, site)
    demand(trial["state"] != "switched", "retain_after_switch", state=trial["state"])
    demand(state["generation"] == payload["service_generation"], "retain_generation_stale",
           current=state["generation"])
    demand(slots.matches(db, site, "active", state["active"]), "active_slot_bytes_inconsistent")
    db.execute("UPDATE trial_rounds SET state = 'closed' WHERE round_id = ? AND state = 'open'",
               (trial["round_id"],))
    receipt_payload = {"site": site, "round": trial["round_id"], "kind": "retain",
                       "generation": state["generation"], "image": state["active"],
                       "decision_id": payload["decision_id"], "permit_id": raw["message_id"]}
    receipt = envelope("retain-ack", receipt_payload)
    existing = db.execute("SELECT * FROM trial_dispositions WHERE site = ? AND round_id = ?",
                          (site, trial["round_id"])).fetchone()
    demand(existing is None, "disposition_exists")
    db.execute("INSERT INTO trial_dispositions VALUES (?, ?, 'retain', ?, ?, ?, NULL, ?)",
               (site, trial["round_id"], request_id, state["generation"], state["active"], receipt["digest"]))
    db.execute("INSERT INTO site_outbox VALUES (?, 'retain-ack', ?, ?, ?, ?)",
               (trial["round_id"], receipt["message_id"], canonical(receipt["payload"]),
                receipt["digest"], "retain-ack-" + trial["round_id"]))
    return accepted("trial_retain_applied", site=site, round=trial["round_id"],
                    generation=state["generation"], image=state["active"],
                    receipt_digest=receipt["digest"]), receipt


def receive_message(db, request):
    r = fields(request, "message")
    msg_type, payload, raw = open_envelope(r["message"])
    existing = db.execute("SELECT * FROM site_inbox WHERE message_id = ?", (raw["message_id"],)).fetchone()
    if existing:
        demand(existing["digest"] == raw["digest"], "message_changed")
        return json_loads(existing["outcome"])
    demand(msg_type in ("go-live-permit", "retain-decision"), "unsupported_message", type=msg_type)
    round_id = key(payload["round"])
    trial = row(db, "SELECT * FROM trial_rounds WHERE round_id = ?", (round_id,), "unknown_round")
    demand(payload["site"] == trial["site"], "permit_site_mismatch")
    request_id = "inbox-" + raw["message_id"]
    if msg_type == "go-live-permit":
        if trial["state"] == "closed":
            return _record_rejection(db, raw, round_id, request_id, "round_closed_permit_rejected")
        if trial["state"] == "switched":
            return _record_rejection(db, raw, round_id, request_id, "round_already_switched")
        outcome, _receipt = _apply_switch(db, trial, payload, raw, request_id)
    else:
        if trial["state"] == "switched":
            return _record_rejection(db, raw, round_id, request_id, "retain_after_switch")
        outcome, _receipt = _apply_retain(db, trial, payload, raw, request_id)
    seq, = db.execute("SELECT COALESCE(MAX(received_seq), 0) + 1 FROM site_inbox").fetchone()
    db.execute("INSERT INTO site_inbox VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (raw["message_id"], msg_type, round_id, canonical(payload), raw["digest"], seq,
                request_id, canonical(outcome)))
    return outcome


def _record_rejection(db, raw, round_id, request_id, code):
    # A rejected permit is durable evidence; return a failure result rather than raise so the
    # journal/savepoint machinery commits the inbox row (same convention as failed readbacks).
    seq, = db.execute("SELECT COALESCE(MAX(received_seq), 0) + 1 FROM site_inbox").fetchone()
    outcome = {"ok": False, "code": code, "round": round_id, "message_id": raw["message_id"]}
    db.execute("INSERT INTO site_inbox VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (raw["message_id"], raw["type"], round_id, canonical(raw["payload"]), raw["digest"], seq,
                request_id, canonical(outcome)))
    return outcome


def close_trial(db, request):
    r = fields(request, "round", "reason")
    round_id, reason = key(r["round"]), key(r["reason"])
    trial = row(db, "SELECT * FROM trial_rounds WHERE round_id = ?", (round_id,), "unknown_round")
    existing = db.execute("SELECT * FROM trial_closures WHERE round_id = ?", (round_id,)).fetchone()
    if existing:
        demand(existing["reason"] == reason, "closure_reason_conflict")
        message = closure_envelope(trial, reason, existing["evidence_digest"])
        return accepted("trial_closure_unchanged", round=round_id, message_id=message["message_id"],
                        digest=message["digest"], evidence_digest=existing["evidence_digest"])
    demand(trial["state"] != "switched", "cannot_close_switched_round", state=trial["state"])
    evidence = {"site": trial["site"], "round": round_id, "reason": reason,
                "standby_image": trial["standby_image"], "standby_hash": trial["standby_hash"],
                "readback_attempt": trial["readback_attempt"], "state": trial["state"]}
    stamp = attempt_digest(evidence)
    db.execute("UPDATE trial_rounds SET state = 'closed' WHERE round_id = ?", (round_id,))
    db.execute("INSERT INTO trial_closures VALUES (?, ?, ?, ?)",
               (round_id, trial["site"], reason, stamp))
    message = closure_envelope(trial, reason, stamp)
    db.execute("INSERT INTO site_outbox VALUES (?, 'trial-closure', ?, ?, ?, ?)",
               (round_id, message["message_id"], canonical(message["payload"]), message["digest"],
                "closure-" + round_id))
    return accepted("trial_closed", round=round_id, reason=reason, evidence_digest=stamp,
                    message_id=message["message_id"], digest=message["digest"])


def closure_envelope(trial, reason, stamp):
    payload = {"site": trial["site"], "round": trial["round_id"], "reason": reason,
               "standby_image": trial["standby_image"], "standby_hash": trial["standby_hash"],
               "readback_attempt": trial["readback_attempt"], "evidence_digest": stamp}
    return envelope("trial-closure", payload)


def outbox_message(db, request):
    r = fields(request, "round", "msg_type")
    round_id, msg_type = key(r["round"]), choice_msg(r["msg_type"])
    item = row(db, "SELECT * FROM site_outbox WHERE round_id = ? AND msg_type = ?",
               (round_id, msg_type), "outbox_message_missing")
    return accepted("outbox_message", message={"message_id": item["message_id"], "type": msg_type,
                                               "payload": json_loads(item["payload"]), "digest": item["digest"]})


def choice_msg(value):
    demand(value in ("trial-report", "cutover-receipt", "retain-ack", "trial-closure"),
           "invalid_choice", options=["trial-report", "cutover-receipt", "retain-ack", "trial-closure"])
    return value


HANDLERS = {
    "set-image-app": set_image_app,
    "equip-site": equip_site,
    "preload-standby": preload_standby,
    "open-trial": open_trial,
    "trial-boot": trial_boot,
    "site-send-report": send_report,
    "site-serve": serve,
    "site-receive": receive_message,
    "close-trial": close_trial,
    "site-outbox-message": outbox_message,
}
