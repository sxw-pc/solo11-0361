"""Control-machine side of the trial boot partition.

The control machine keeps an independent SQLite ledger.  It can receive a site
report, stage a preparation notice, release an executable go-live permit, and
hold a single-use retain grant for the site's original generation.  Releasing
an executable permit simultaneously records an independent, recoverable retain
restriction: the retain grant can no longer be written off until a site receipt
returns.  A late permit whose round was closed and handed back is accepted by
the transport but cannot produce a second disposition once the handback is
booked and the grant is used.
"""
import json

from .codec import absent, accepted, canonical, demand, fields, key, number, row
from .trial import envelope, open_envelope


def json_loads(value):
    return json.loads(value)


# --- retain grant ------------------------------------------------------------

def record_grant(db, request):
    r = fields(request, "grant", "site", "generation", "operator", "issuer")
    grant, site, operator, issuer = (key(r[name]) for name in ("grant", "site", "operator", "issuer"))
    generation = number(r["generation"], minimum=1)
    demand(issuer == "continuity-desk" and operator != issuer, "wrong_recovery_authority")
    absent(db, "SELECT 1 FROM control_grants WHERE grant_id = ?", (grant,), "grant_exists")
    db.execute("INSERT INTO control_grants VALUES (?, ?, ?, ?, ?, 'held')",
               (grant, site, generation, operator, issuer))
    return accepted("control_grant_recorded", grant=grant, site=site, generation=generation, state="held")


def _round_guard(db, site, round_id, grant_id=None):
    disposition = db.execute("SELECT * FROM control_dispositions WHERE site = ? AND round_id = ?",
                             (site, round_id)).fetchone()
    demand(disposition is None, "disposition_exists")
    if grant_id is not None:
        grant = row(db, "SELECT * FROM control_grants WHERE grant_id = ?", (grant_id,), "unknown_grant")
        demand((grant["site"], grant["generation"]) == (site, _service_generation(db, site, round_id)),
               "grant_scope_mismatch")
        demand(grant["state"] != "used", "grant_already_used")
        return grant
    return None


def _service_generation(db, site, round_id):
    item = row(db, "SELECT payload FROM control_reports WHERE site = ? AND round_id = ?",
               (site, round_id), "report_not_received")
    return json_loads(item["payload"])["generation"]


# --- site report intake ------------------------------------------------------

def receive_report(db, request):
    r = fields(request, "message")
    msg_type, payload, raw = open_envelope(r["message"])
    demand(msg_type == "trial-report", "unsupported_message", type=msg_type)
    site, round_id = key(payload["site"]), key(payload["round"])
    existing = db.execute("SELECT * FROM control_reports WHERE site = ? AND round_id = ?",
                          (site, round_id)).fetchone()
    if existing:
        demand(existing["report_digest"] == raw["digest"], "report_changed")
        return accepted("report_already_booked", site=site, round=round_id, digest=raw["digest"])
    demand(payload["generation"] >= 1, "invalid_report_generation")
    db.execute("INSERT INTO control_reports VALUES (?, ?, ?, ?, ?)",
               (site, round_id, raw["digest"], canonical(payload), "report-" + round_id))
    seq, = db.execute("SELECT COALESCE(MAX(received_seq), 0) + 1 FROM control_inbox").fetchone()
    outcome = accepted("report_booked", site=site, round=round_id, digest=raw["digest"])
    db.execute("INSERT INTO control_inbox VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (raw["message_id"], msg_type, round_id, canonical(payload), raw["digest"], seq,
                "report-" + round_id, canonical(outcome)))
    return outcome


# --- permit preparation and release -----------------------------------------

def _report_payload(db, site, round_id):
    item = row(db, "SELECT payload FROM control_reports WHERE site = ? AND round_id = ?",
               (site, round_id), "report_not_received")
    report_payload = json_loads(item["payload"])
    demand(report_payload["site"] == site, "report_site_mismatch")
    return report_payload


def _permit_payload(db, request):
    r = fields(request, "round", "site")
    site, round_id = key(r["site"]), key(r["round"])
    report_payload = _report_payload(db, site, round_id)
    return site, round_id, report_payload


def prepare_permit(db, request):
    # A preparation notice leaves the actual cutover decision with the control machine:
    # it is not independently executable and no retain restriction is created.
    site, round_id, report_payload = _permit_payload(db, request)
    _round_guard(db, site, round_id)
    payload = {**report_payload, "status": "prepared"}
    message = envelope("permit-notice", payload)
    existing = db.execute("SELECT * FROM control_outbox WHERE message_id = ?",
                          (message["message_id"],)).fetchone()
    if existing:
        demand(existing["state"] == "prepared", "permit_already_released")
        return accepted("permit_preparation_unchanged", round=round_id, message_id=message["message_id"],
                        digest=message["digest"], state="prepared", payload=payload)
    db.execute("INSERT INTO control_outbox VALUES (?, 'permit-notice', ?, ?, ?, ?, ?, 'prepared')",
               (message["message_id"], site, round_id, "prepare-" + round_id,
                canonical(payload), message["digest"]))
    return accepted("permit_prepared", round=round_id, message_id=message["message_id"],
                    digest=message["digest"], state="prepared", payload=payload)


def release_permit(db, request):
    # Releasing an executable permit hands this round's cutover right to the site.  Before the
    # bytes leave the sending process, an independent retain restriction is durably recorded so
    # the grant cannot be written off while the permit is in flight or later delivered.
    r = fields(request, "round", "site", "grant")
    site, round_id, grant_id = key(r["site"]), key(r["round"]), key(r["grant"])
    grant = _round_guard(db, site, round_id, grant_id)
    report_payload = _report_payload(db, site, round_id)
    payload = {"site": site, "round": round_id, "service_generation": report_payload["generation"],
               "standby_image": report_payload["standby_image"],
               "standby_hash": report_payload["standby_hash"],
               "readback_attempt": report_payload["readback_attempt"],
               "evidence_digest": report_payload["evidence_digest"],
               "grant": grant_id}
    message = envelope("go-live-permit", payload)
    existing = db.execute("SELECT * FROM control_outbox WHERE round_id = ? AND msg_type = 'go-live-permit'",
                          (round_id,)).fetchone()
    if existing:
        demand(existing["digest"] == message["digest"], "permit_changed")
        demand(existing["state"] == "released", "permit_state_conflict")
        return accepted("permit_release_unchanged", round=round_id, message_id=message["message_id"],
                        digest=message["digest"], state="released", payload=payload)
    absent(db, "SELECT 1 FROM control_restrictions WHERE site = ? AND round_id = ?",
           (site, round_id), "restriction_exists")
    db.execute("INSERT INTO control_outbox VALUES (?, 'go-live-permit', ?, ?, ?, ?, ?, 'released')",
               (message["message_id"], site, round_id, "permit-" + round_id,
                canonical(payload), message["digest"]))
    db.execute("UPDATE control_grants SET state = 'restricted' WHERE grant_id = ?", (grant_id,))
    db.execute("INSERT INTO control_restrictions VALUES (?, ?, ?, ?, 'active')",
               (site, round_id, grant_id, message["message_id"]))
    return accepted("permit_released", round=round_id, message_id=message["message_id"],
                    digest=message["digest"], state="released", payload=payload)


def outbox_message(db, request):
    r = fields(request, "request_id")
    request_id = key(r["request_id"])
    item = row(db, "SELECT * FROM control_outbox WHERE request_id = ?", (request_id,),
               "outbox_message_missing")
    return accepted("outbox_message", state=item["state"],
                    message={"message_id": item["message_id"], "type": item["msg_type"],
                             "payload": json_loads(item["payload"]), "digest": item["digest"]})


# --- one-shot retain while decision rights remain on the control side --------

def retain_now(db, request):
    r = fields(request, "round", "site", "grant", "decision")
    site, round_id, grant_id, decision = (key(r[name]) for name in ("site", "round", "grant", "decision"))
    grant = _round_guard(db, site, round_id, grant_id)
    demand(grant["state"] == "held", "grant_not_held", state=grant["state"])
    absent(db, "SELECT 1 FROM control_restrictions WHERE site = ? AND round_id = ?",
           (site, round_id), "restriction_exists")
    service_generation = _service_generation(db, site, round_id)
    payload = {"site": site, "round": round_id, "decision_id": decision,
               "service_generation": service_generation, "grant": grant_id}
    message = envelope("retain-decision", payload)
    db.execute("INSERT INTO control_outbox VALUES (?, 'retain-decision', ?, ?, ?, ?, ?, 'released')",
               (message["message_id"], site, round_id, "retain-" + round_id,
                canonical(payload), message["digest"]))
    db.execute("UPDATE control_grants SET state = 'used' WHERE grant_id = ?", (grant_id,))
    db.execute("INSERT INTO control_restrictions VALUES (?, ?, ?, NULL, 'finalized')",
               (site, round_id, grant_id))
    db.execute("INSERT INTO control_dispositions VALUES (?, ?, 'retain', ?, ?, ?)",
               (site, round_id, grant_id, "retain-" + round_id, message["digest"]))
    return accepted("retain_decided", round=round_id, grant=grant_id, message_id=message["message_id"],
                    digest=message["digest"], payload=payload)


# --- site receipts and handbacks --------------------------------------------

def receive_site_message(db, request):
    r = fields(request, "message")
    msg_type, payload, raw = open_envelope(r["message"])
    existing = db.execute("SELECT * FROM control_inbox WHERE message_id = ?",
                          (raw["message_id"],)).fetchone()
    if existing:
        demand(existing["digest"] == raw["digest"], "message_changed")
        return json_loads(existing["outcome"])
    demand(msg_type in ("cutover-receipt", "retain-ack", "trial-closure"),
           "unsupported_message", type=msg_type)
    site, round_id = key(payload["site"]), key(payload["round"])
    seq, = db.execute("SELECT COALESCE(MAX(received_seq), 0) + 1 FROM control_inbox").fetchone()
    request_id = "inbox-" + raw["message_id"]

    if msg_type == "cutover-receipt":
        row(db, "SELECT 1 FROM control_reports WHERE site = ? AND round_id = ?",
        (site, round_id), "report_not_received")
        demand(payload["kind"] == "switch", "receipt_kind_mismatch")
        permit = row(db, "SELECT * FROM control_outbox WHERE round_id = ? AND msg_type = 'go-live-permit'",
                     (round_id,), "permit_not_released")
        demand(permit["state"] == "released", "permit_state_conflict")
        demand(payload["permit_id"] == permit["message_id"], "receipt_permit_mismatch")
        permit_payload = json_loads(permit["payload"])
        demand(payload["generation"] == permit_payload["service_generation"] + 1, "receipt_generation_mismatch")
        demand(payload["image"] == permit_payload["standby_image"], "receipt_image_mismatch")
        demand(payload["evidence_digest"] == permit_payload["evidence_digest"], "receipt_evidence_mismatch")
        restriction = row(db, "SELECT * FROM control_restrictions WHERE site = ? AND round_id = ?",
                          (site, round_id), "restriction_missing")
        grant = row(db, "SELECT * FROM control_grants WHERE grant_id = ?",
                    (restriction["grant_id"],), "unknown_grant")
        demand(grant["state"] == "restricted", "grant_state_conflict")
        db.execute("UPDATE control_grants SET state = 'used' WHERE grant_id = ?", (grant["grant_id"],))
        db.execute("UPDATE control_restrictions SET state = 'finalized' WHERE site = ? AND round_id = ?",
                   (site, round_id))
        db.execute("UPDATE control_outbox SET state = 'delivered' WHERE message_id = ?",
                   (permit["message_id"],))
        db.execute("INSERT INTO control_dispositions VALUES (?, ?, 'switch', NULL, ?, ?)",
                   (site, round_id, request_id, raw["digest"]))
        outcome = accepted("cutover_booked", site=site, round=round_id, generation=payload["generation"],
                           grant=grant["grant_id"], digest=raw["digest"])

    elif msg_type == "retain-ack":
        decision = row(db, "SELECT * FROM control_outbox WHERE round_id = ? AND msg_type = 'retain-decision'",
                       (round_id,), "retain_not_decided")
        decision_payload = json_loads(decision["payload"])
        demand(payload["decision_id"] == decision_payload["decision_id"], "retain_decision_mismatch")
        demand(payload["kind"] == "retain", "receipt_kind_mismatch")
        demand(payload["generation"] == decision_payload["service_generation"],
               "retain_generation_mismatch")
        db.execute("UPDATE control_outbox SET state = 'delivered' WHERE message_id = ?",
                   (decision["message_id"],))
        row_d = row(db, "SELECT * FROM control_dispositions WHERE site = ? AND round_id = ?",
                    (site, round_id), "disposition_missing")
        demand(row_d["kind"] == "retain", "disposition_kind_mismatch")
        outcome = accepted("retain_ack_booked", site=site, round=round_id, digest=raw["digest"])

    else:  # trial-closure: site surrendered execution rights without using the permit
        row(db, "SELECT 1 FROM control_reports WHERE site = ? AND round_id = ?",
        (site, round_id), "report_not_received")
        key(payload["reason"])
        demand(isinstance(payload["evidence_digest"], str) and len(payload["evidence_digest"]) == 64,
               "closure_evidence_invalid")
        outstanding = db.execute("""SELECT * FROM control_dispositions WHERE site = ? AND round_id = ?""",
                                 (site, round_id)).fetchone()
        demand(outstanding is None, "disposition_exists")
        switched = db.execute("""SELECT 1 FROM control_inbox WHERE round_id = ? AND msg_type = 'cutover-receipt'""",
                              (round_id,)).fetchone()
        demand(switched is None, "switched_round_cannot_close")
        db.execute("INSERT INTO control_dispositions VALUES (?, ?, 'retain', NULL, ?, ?)",
                   (site, round_id, request_id, raw["digest"]))
        outcome = accepted("closure_booked", site=site, round=round_id,
                           evidence_digest=payload["evidence_digest"], digest=raw["digest"])

    db.execute("INSERT INTO control_inbox VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (raw["message_id"], msg_type, round_id, canonical(payload), raw["digest"], seq,
                request_id, canonical(outcome)))
    return outcome


def settle_retain_after_closure(db, request):
    # Once a valid handback is booked, the original single-use grant produces the one retain.
    r = fields(request, "round", "site", "grant")
    site, round_id, grant_id = key(r["site"]), key(r["round"]), key(r["grant"])
    closure = row(db, "SELECT * FROM control_inbox WHERE round_id = ? AND msg_type = 'trial-closure'",
                  (round_id,), "closure_not_received")
    grant = row(db, "SELECT * FROM control_grants WHERE grant_id = ?", (grant_id,), "unknown_grant")
    # The same single-use grant may still be held (preparation path) or restricted by a permit
    # that left the sending process and was handed back unexercised.  A used grant cannot settle.
    demand(grant["site"] == site and grant["state"] in ("held", "restricted"), "grant_not_settleable",
           state=grant["state"])
    disposition = row(db, "SELECT * FROM control_dispositions WHERE site = ? AND round_id = ?",
                      (site, round_id), "disposition_missing")
    demand(disposition["kind"] == "retain" and disposition["grant_id"] is None,
           "disposition_not_handback_retain")
    service_generation = _service_generation(db, site, round_id)
    payload = {"site": site, "round": round_id, "decision_id": "retain-" + round_id,
               "service_generation": service_generation, "grant": grant_id}
    message = envelope("retain-decision", payload)
    db.execute("INSERT INTO control_outbox VALUES (?, 'retain-decision', ?, ?, ?, ?, ?, 'released')",
               (message["message_id"], site, round_id, "retain-" + round_id,
                canonical(payload), message["digest"]))
    db.execute("UPDATE control_grants SET state = 'used' WHERE grant_id = ?", (grant_id,))
    restriction = db.execute("SELECT * FROM control_restrictions WHERE site = ? AND round_id = ?",
                             (site, round_id)).fetchone()
    if restriction is None:
        db.execute("INSERT INTO control_restrictions VALUES (?, ?, ?, NULL, 'finalized')",
                   (site, round_id, grant_id))
    else:
        db.execute("UPDATE control_restrictions SET state = 'finalized' WHERE site = ? AND round_id = ?",
                   (site, round_id))
    db.execute("UPDATE control_dispositions SET grant_id = ? WHERE site = ? AND round_id = ?",
               (grant_id, site, round_id))
    return accepted("retain_settled", round=round_id, grant=grant_id, message_id=message["message_id"],
                    digest=message["digest"], payload=payload)


HANDLERS = {
    "control-record-grant": record_grant,
    "control-receive-report": receive_report,
    "control-prepare-permit": prepare_permit,
    "control-release-permit": release_permit,
    "control-outbox-message": outbox_message,
    "control-retain-now": retain_now,
    "control-receive": receive_site_message,
    "control-settle-retain": settle_retain_after_closure,
}
