"""Trial boot partition: single-site, single-round business continuation.

Two durable SQLite ledgers (site and control) that never read each other's
files, plus a third carrier directory, stand in for the disconnected edge
station and the remote control machine.  Connections are closed and reopened to
model process restarts; one test additionally drives the CLI as separate OS
processes and confirms the sender can exit while detached bytes remain readable.
"""
import json
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from edgebundle import carrier
from edgebundle.audit import audit
from edgebundle.content import describe_tree
from edgebundle.service import Service
from edgebundle.store import connect, snapshot
from edgebundle.trial import envelope

A_TREE = {"app/config": "common", "app/service": "service-a"}
B_TREE = {"app/config": "common", "app/accelerator": "on", "app/service": "service-b"}


def files(tree):
    return [{"path": name, "content": value} for name, value in sorted(tree.items())]


class Process:
    """One independently opened ledger connection, like a separate local process."""

    def __init__(self, db_path, seq):
        self.db_path = Path(db_path)
        self.seq = seq

    def __enter__(self):
        self.conn = connect(self.db_path)
        self.service = Service(self.conn)
        return self

    def __exit__(self, *exc):
        self.conn.close()

    def command(self, action, payload):
        self.seq[0] += 1
        return self.service.command(action, f"req-{self.seq[0]:04d}", payload)

    def rows(self, table):
        return snapshot(self.conn, table)


class PartitionHarness(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.site_db = self.root / "site" / "edge.sqlite"
        self.control_db = self.root / "control" / "control.sqlite"
        self.site_db.parent.mkdir()
        self.control_db.parent.mkdir()
        self.spool = self.root / "carrier"
        self.seq = [0]

    def site(self):
        return Process(self.site_db, self.seq)

    def control(self):
        return Process(self.control_db, self.seq)

    def build(self, accelerator):
        with self.site() as site:
            c = site.command
            c("declare-release", {"release": "rel-a", "platform": "arm64", "manifest": describe_tree(A_TREE)})
            c("declare-release", {"release": "rel-b", "platform": "arm64", "manifest": describe_tree(B_TREE)})
            c("record-cartridge", {"cartridge": "cart-a", "target": "rel-a", "format": "full",
                                   "entries": files(A_TREE)})
            c("materialize", {"image": "img-a", "cartridge": "cart-a"})
            c("record-cartridge", {"cartridge": "cart-b", "target": "rel-b", "format": "full",
                                   "entries": files(B_TREE)})
            c("materialize", {"image": "img-b", "cartridge": "cart-b"})
            c("set-image-app", {"image": "img-a", "service": "service-a", "requires": ["common"]})
            c("set-image-app", {"image": "img-b", "service": "service-b",
                                "requires": ["common", "accelerator"]})
            c("register-site", {"site": "ridge", "platform": "arm64", "quota": 4096})
            c("observe-site", {"site": "ridge", "generation": 0, "revision": 1,
                               "previous": None, "observed": []})
            # Original build, copy, readback, activation, and physical scan make A generation 1.
            c("start-stage", {"stage": "stage-a", "site": "ridge", "image": "img-a"})
            c("copy-files", {"stage": "stage-a", "files": files(A_TREE)})
            c("verify-stage", {"stage": "stage-a"})
            c("activate", {"stage": "stage-a"})
            c("scan-site", {"site": "ridge", "generation": 1, "revision": 2, "previous": 1})
            apps = ["common", "accelerator"] if accelerator else ["common"]
            c("equip-site", {"site": "ridge", "apps": apps})
            # B is fully preloaded into the fixed standby slot with a passing readback.
            c("start-stage", {"stage": "stage-b", "site": "ridge", "image": "img-b"})
            c("copy-files", {"stage": "stage-b", "files": files(B_TREE)})
            readback = c("verify-stage", {"stage": "stage-b"})
            c("preload-standby", {"site": "ridge", "stage": "stage-b"})
            self.readback_attempt = readback["attempt"]
        with self.control() as control:
            result = control.command("control-record-grant",
                                     {"grant": "retain-1", "site": "ridge", "generation": 1,
                                      "operator": "tech", "issuer": "continuity-desk"})
            self.assertTrue(result["ok"], result)

    def open_and_boot(self, expect_pass=True):
        with self.site() as site:
            opened = site.command("open-trial", {"round": "round-1", "site": "ridge"})
            self.assertTrue(opened["ok"], opened)
            boot = site.command("trial-boot", {"round": "round-1"})
            self.assertEqual(boot["ok"], expect_pass, boot)
            return boot

    def report_to_control(self):
        with self.site() as site:
            staged = site.command("site-send-report", {"round": "round-1"})
            self.assertTrue(staged["ok"], staged)
            report = site.command("site-outbox-message",
                                  {"round": "round-1", "msg_type": "trial-report"})["message"]
        with self.control() as control:
            booked = control.command("control-receive-report", {"message": report})
            self.assertTrue(booked["ok"], booked)
        return report

    def release_permit(self):
        with self.control() as control:
            released = control.command("control-release-permit",
                                       {"round": "round-1", "site": "ridge", "grant": "retain-1"})
            self.assertTrue(released["ok"], released)
            message = control.command("control-outbox-message",
                                      {"request_id": "permit-round-1"})["message"]
        carrier.dispatch(self.spool, message)
        return message

    def serve(self, process):
        return process.command("site-serve", {"site": "ridge"})


class ScenarioOne(PartitionHarness):
    def test_no_accelerator_readback_passes_but_boot_fails_and_a_kept_serving(self):
        self.build(accelerator=False)
        boot = self.open_and_boot(expect_pass=False)
        self.assertEqual(boot["code"], "trial_boot_failed")
        self.assertEqual(boot["missing_apps"], ["accelerator"])
        with self.site() as site:
            # The physical readback still passed; only the actual boot failed.
            readbacks = [row for row in site.rows("readbacks") if row["stage"] == "stage-b"]
            self.assertTrue(any(row["passed"] for row in readbacks))
            # The original activation entry must not bypass the trial partition.
            blocked = site.command("activate", {"stage": "stage-b"})
            self.assertEqual(blocked["code"], "trial_activate_blocked")
            # No successful boot evidence means no report can leave the site.
            no_report = site.command("site-send-report", {"round": "round-1"})
            self.assertEqual(no_report["code"], "no_passing_trial_boot")
            serving = self.serve(site)
            self.assertEqual((serving["service"], serving["generation"]), ("service-a", 1))
            self.assertEqual(site.rows("trial_dispositions"), [])
        # The remote retain grant was never written off.
        with self.control() as control:
            self.assertEqual(control.rows("control_grants")[0]["state"], "held")
            self.assertEqual(control.rows("control_restrictions"), [])
        # Reopening the site ledger points at the same durable facts.
        with self.site() as reopened:
            self.assertEqual(self.serve(reopened)["service"], "service-a")
            self.assertEqual(reopened.rows("trial_attempts")[0]["passed"], 0)


class ScenarioTwo(PartitionHarness):
    def test_executable_permit_transfers_cutover_right_and_restriction_survives_restart(self):
        self.build(accelerator=True)
        self.open_and_boot()
        with self.site() as site:
            self.assertEqual(self.serve(site)["service"], "service-a")
        self.report_to_control()
        permit = self.release_permit()

        # Before any receiver touches it, a third party can read the detached bytes.
        self.assertEqual(carrier.pending(self.spool), [permit["message_id"] + ".json"])
        detached = carrier.verify_detached(self.spool, permit)
        self.assertTrue(detached["detached"])

        # A brand new control process reopens the ledger while the site is unreachable.
        with self.control() as restarted:
            blocked = restarted.command("control-retain-now",
                                        {"round": "round-1", "site": "ridge",
                                         "grant": "retain-1", "decision": "d-1"})
            self.assertEqual(blocked["code"], "grant_not_held")
            self.assertEqual(restarted.rows("control_grants")[0]["state"], "restricted")
            restriction = restarted.rows("control_restrictions")[0]
            self.assertEqual((restriction["state"], restriction["message_id"]),
                             ("active", permit["message_id"]))
            self.assertEqual(restarted.rows("control_dispositions"), [])

        # No new authorization message or site retry: the first packet now reaches the site.
        delivered = carrier.deliver(self.spool, carrier.pending(self.spool)[0])
        with self.site() as site:
            applied = site.command("site-receive", {"message": delivered})
            self.assertEqual(applied["code"], "trial_switch_applied")
            self.assertEqual(applied["generation"], 2)
            serving = self.serve(site)
            self.assertEqual((serving["service"], serving["generation"]), ("service-b", 2))
            receipt = site.command("site-outbox-message",
                                   {"round": "round-1", "msg_type": "cutover-receipt"})["message"]
            site_disposition = site.rows("trial_dispositions")[0]

        carrier.dispatch(self.spool, receipt)
        receipt_msg = carrier.deliver(self.spool, carrier.pending(self.spool)[0])
        with self.control() as control:
            booked = control.command("control-receive", {"message": receipt_msg})
            self.assertEqual(booked["code"], "cutover_booked")
            # Re-delivering a receipt is idempotent and creates no second disposition.
            self.assertEqual(control.command("control-receive", {"message": receipt_msg})["code"],
                             "cutover_booked")
            self.assertEqual(control.rows("control_grants")[0]["state"], "used")
            control_disposition = control.rows("control_dispositions")[0]
            self.assertEqual(len(control.rows("control_dispositions")), 1)

        # Both ledgers hold receipts that point at the same original switch.
        self.assertEqual(site_disposition["kind"], control_disposition["kind"])
        self.assertEqual(site_disposition["receipt_digest"], receipt_msg["digest"])
        self.assertEqual(control_disposition["receipt_digest"], receipt_msg["digest"])
        with self.site() as reopened:
            self.assertEqual(reopened.rows("trial_dispositions")[0]["receipt_digest"],
                             site_disposition["receipt_digest"])

    def test_preparation_packet_keeps_decision_with_control_and_late_packet_keeps_a(self):
        self.build(accelerator=True)
        self.open_and_boot()
        self.report_to_control()
        with self.control() as control:
            prepared = control.command("control-prepare-permit",
                                       {"round": "round-1", "site": "ridge"})
            self.assertTrue(prepared["ok"], prepared)
            packet = control.command("control-outbox-message",
                                     {"request_id": "prepare-round-1"})["message"]
            # Preparation creates no retain restriction and leaves the grant held.
            self.assertEqual(control.rows("control_grants")[0]["state"], "held")
            self.assertEqual(control.rows("control_restrictions"), [])
        carrier.dispatch(self.spool, packet)

        # Restarted control completes the retain itself with the original grant.
        with self.control() as restarted:
            retained = restarted.command("control-retain-now",
                                         {"round": "round-1", "site": "ridge",
                                          "grant": "retain-1", "decision": "d-1"})
            self.assertEqual(retained["code"], "retain_decided")
            self.assertEqual(restarted.rows("control_grants")[0]["state"], "used")
            retain_msg = restarted.command("control-outbox-message",
                                           {"request_id": "retain-round-1"})["message"]

        # The late preparation packet is not executable and cannot move the site off A.
        late = carrier.deliver(self.spool, carrier.pending(self.spool)[0])
        with self.site() as site:
            refused = site.command("site-receive", {"message": late})
            self.assertEqual(refused["code"], "unsupported_message")
            self.assertEqual(self.serve(site)["service"], "service-a")

        # The retain decision then applies while B's preload stays in place.
        carrier.dispatch(self.spool, retain_msg)
        retain_delivered = carrier.deliver(self.spool, carrier.pending(self.spool)[0])
        with self.site() as site:
            ack = site.command("site-receive", {"message": retain_delivered})
            self.assertEqual(ack["code"], "trial_retain_applied")
            self.assertEqual(self.serve(site)["service"], "service-a")
            self.assertTrue(site.rows("standby_slots"))
            self.assertTrue(site.rows("standby_files"))


class ScenarioThree(PartitionHarness):
    def test_switch_persists_when_site_exits_before_receipt_and_is_booked_once(self):
        self.build(accelerator=True)
        self.open_and_boot()
        self.report_to_control()
        permit = self.release_permit()
        delivered = carrier.deliver(self.spool, carrier.pending(self.spool)[0])

        # The site process applies the switch, then exits before sending the receipt.
        with self.site() as site:
            applied = site.command("site-receive", {"message": delivered})
            self.assertEqual(applied["code"], "trial_switch_applied")
            self.assertEqual(self.serve(site)["generation"], 2)

        # A restarted control process still cannot write off the original retain grant.
        with self.control() as restarted:
            blocked = restarted.command("control-retain-now",
                                        {"round": "round-1", "site": "ridge",
                                         "grant": "retain-1", "decision": "d-1"})
            self.assertEqual(blocked["code"], "grant_not_held")

        # Re-fetch the durable disposition from the restarted site process.
        with self.site() as reopened:
            receipt = reopened.command("site-outbox-message",
                                       {"round": "round-1", "msg_type": "cutover-receipt"})["message"]
            # Replaying the same permit message returns the stored outcome without a new row.
            same = reopened.command("site-receive", {"message": delivered})
            self.assertEqual(same["code"], "trial_switch_applied")
            # A distinct second permit for the same switched round is rejected and recorded.
            forged_payload = dict(delivered["payload"], grant="retain-other")
            forged = envelope("go-live-permit", forged_payload)
            rejection = reopened.command("site-receive", {"message": forged})
            self.assertEqual(rejection["code"], "round_already_switched")
            self.assertEqual(len(reopened.rows("trial_dispositions")), 1)
            self.assertEqual(reopened.rows("trial_rounds")[0]["state"], "switched")

        carrier.dispatch(self.spool, receipt)
        receipt_msg = carrier.deliver(self.spool, carrier.pending(self.spool)[0])
        with self.control() as control:
            booked = control.command("control-receive", {"message": receipt_msg})
            self.assertEqual(booked["code"], "cutover_booked")
            self.assertEqual(len(control.rows("control_dispositions")), 1)
            self.assertEqual(control.rows("control_grants")[0]["state"], "used")


class ScenarioFour(PartitionHarness):
    def test_handback_neutralizes_late_permit_and_settles_one_retain(self):
        self.build(accelerator=True)
        self.open_and_boot()
        self.report_to_control()
        self.release_permit()
        names = carrier.pending(self.spool)
        self.assertEqual(len(names), 1)

        # The site closes execution eligibility before the late permit is received.
        with self.site() as site:
            closed = site.command("close-trial", {"round": "round-1", "reason": "operator-hold"})
            self.assertEqual(closed["code"], "trial_closed")
            closure = site.command("site-outbox-message",
                                   {"round": "round-1", "msg_type": "trial-closure"})["message"]

        # Until the handback arrives, the remote machine cannot write off the retain.
        with self.control() as restarted:
            blocked = restarted.command("control-retain-now",
                                        {"round": "round-1", "site": "ridge",
                                         "grant": "retain-1", "decision": "d-1"})
            self.assertEqual(blocked["code"], "grant_not_held")

        # The original permit delivered to a closed site must not cut over, bytes unchanged.
        late = carrier.deliver(self.spool, names[0])
        with self.site() as site:
            refused = site.command("site-receive", {"message": late})
            self.assertEqual(refused["code"], "round_closed_permit_rejected")
            serving = self.serve(site)
            self.assertEqual((serving["service"], serving["generation"]), ("service-a", 1))

        # Once the handback is booked, the same grant settles exactly one retain.
        carrier.dispatch(self.spool, closure)
        closure_msg = carrier.deliver(self.spool, carrier.pending(self.spool)[0])
        with self.control() as control:
            booked = control.command("control-receive", {"message": closure_msg})
            self.assertEqual(booked["code"], "closure_booked")
            self.assertEqual(control.rows("control_grants")[0]["state"], "restricted")
            settled = control.command("control-settle-retain",
                                      {"round": "round-1", "site": "ridge", "grant": "retain-1"})
            self.assertEqual(settled["code"], "retain_settled")
            self.assertEqual(control.rows("control_grants")[0]["state"], "used")
            again = control.command("control-settle-retain",
                                    {"round": "round-1", "site": "ridge", "grant": "retain-1"})
            self.assertEqual(again["code"], "grant_not_settleable")
            self.assertEqual(len(control.rows("control_dispositions")), 1)
            retain_msg = control.command("control-outbox-message",
                                         {"request_id": "retain-round-1"})["message"]

        carrier.dispatch(self.spool, retain_msg)
        retain_delivered = carrier.deliver(self.spool, carrier.pending(self.spool)[0])
        with self.site() as site:
            ack = site.command("site-receive", {"message": retain_delivered})
            self.assertEqual(ack["code"], "trial_retain_applied")
            # B preload and the original passing readback evidence are retained.
            self.assertEqual(site.rows("standby_slots")[0]["image"], "img-b")
            self.assertTrue(site.rows("standby_files"))
            self.assertTrue(any(row["passed"] for row in site.rows("readbacks")
                                if row["stage"] == "stage-b"))
            self.assertEqual(self.serve(site)["service"], "service-a")

    def test_switched_round_cannot_hand_back_a_non_execution_statement(self):
        self.build(accelerator=True)
        self.open_and_boot()
        self.report_to_control()
        self.release_permit()
        delivered = carrier.deliver(self.spool, carrier.pending(self.spool)[0])
        with self.site() as site:
            self.assertEqual(site.command("site-receive", {"message": delivered})["code"],
                             "trial_switch_applied")
            refused = site.command("close-trial", {"round": "round-1", "reason": "late"})
            self.assertEqual(refused["code"], "cannot_close_switched_round")
            self.assertEqual(site.rows("trial_closures"), [])


class PartitionGuards(PartitionHarness):
    def test_permit_with_mismatched_readback_facts_is_rejected(self):
        self.build(accelerator=True)
        self.open_and_boot()
        self.report_to_control()
        self.release_permit()
        delivered = carrier.deliver(self.spool, carrier.pending(self.spool)[0])
        # Rebuild a well-formed envelope whose readback round no longer matches the site facts.
        altered = dict(delivered["payload"], readback_attempt=delivered["payload"]["readback_attempt"] + 1)
        forged = envelope("go-live-permit", altered)
        with self.site() as site:
            refused = site.command("site-receive", {"message": forged})
            self.assertEqual(refused["code"], "permit_readback_mismatch")
            self.assertEqual(self.serve(site)["service"], "service-a")
            self.assertEqual(site.rows("trial_dispositions"), [])

    def test_tampered_envelope_digest_is_rejected(self):
        self.build(accelerator=True)
        self.open_and_boot()
        self.report_to_control()
        self.release_permit()
        delivered = carrier.deliver(self.spool, carrier.pending(self.spool)[0])
        tampered = dict(delivered, payload=dict(delivered["payload"], grant="forged"))
        with self.site() as site:
            refused = site.command("site-receive", {"message": tampered})
            self.assertEqual(refused["code"], "message_digest_mismatch")

    def test_ordinary_install_without_standby_keeps_plain_activation(self):
        # A normal install that never enters the trial partition behaves exactly as before.
        with self.site() as site:
            c = site.command
            c("declare-release", {"release": "rel-a", "platform": "arm64", "manifest": describe_tree(A_TREE)})
            c("record-cartridge", {"cartridge": "cart-a", "target": "rel-a", "format": "full",
                                   "entries": files(A_TREE)})
            c("materialize", {"image": "img-a", "cartridge": "cart-a"})
            c("set-image-app", {"image": "img-a", "service": "service-a", "requires": ["common"]})
            c("register-site", {"site": "plain", "platform": "arm64", "quota": 4096})
            c("observe-site", {"site": "plain", "generation": 0, "revision": 1,
                               "previous": None, "observed": []})
            c("start-stage", {"stage": "plain-stage", "site": "plain", "image": "img-a"})
            c("copy-files", {"stage": "plain-stage", "files": files(A_TREE)})
            c("verify-stage", {"stage": "plain-stage"})
            activated = c("activate", {"stage": "plain-stage"})
            self.assertEqual(activated["code"], "release_activated")
            self.assertEqual(site.rows("standby_slots"), [])

    def test_both_ledgers_audit_clean_after_full_partition_run(self):
        self.build(accelerator=True)
        self.open_and_boot()
        self.report_to_control()
        permit = self.release_permit()
        delivered = carrier.deliver(self.spool, carrier.pending(self.spool)[0])
        with self.site() as site:
            self.assertEqual(site.command("site-receive", {"message": delivered})["code"],
                             "trial_switch_applied")
            receipt = site.command("site-outbox-message",
                                   {"round": "round-1", "msg_type": "cutover-receipt"})["message"]
        carrier.dispatch(self.spool, receipt)
        receipt_msg = carrier.deliver(self.spool, carrier.pending(self.spool)[0])
        with self.control() as control:
            self.assertTrue(control.command("control-receive", {"message": receipt_msg})["ok"])
        with closing(connect(self.site_db)) as db:
            self.assertTrue(audit(db)["verified"], audit(db))
        with closing(connect(self.control_db)) as db:
            self.assertTrue(audit(db)["verified"], audit(db))


class RealProcessHandoff(PartitionHarness):
    def test_reopened_ledgers_still_point_receipts_at_the_original_disposition(self):
        self.build(accelerator=True)
        self.open_and_boot()
        self.report_to_control()
        permit = self.release_permit()
        delivered = carrier.deliver(self.spool, carrier.pending(self.spool)[0])
        with self.site() as site:
            applied = site.command("site-receive", {"message": delivered})
            self.assertTrue(applied["ok"], applied)
            receipt = site.command("site-outbox-message",
                                   {"round": "round-1", "msg_type": "cutover-receipt"})["message"]
        carrier.dispatch(self.spool, receipt)
        receipt_msg = carrier.deliver(self.spool, carrier.pending(self.spool)[0])
        with self.control() as control:
            self.assertTrue(control.command("control-receive", {"message": receipt_msg})["ok"])

        # Reopen both ledgers as fresh processes and re-query the stored receipts.
        with self.site() as site:
            site_row = site.rows("trial_dispositions")[0]
            site_inbox = site.rows("site_inbox")
            self.assertEqual(site_row["receipt_digest"], receipt_msg["digest"])
            self.assertEqual(site_row["request_id"], "inbox-" + delivered["message_id"])
            # The inbox outcome still resolves to the same switch, not a new disposition.
            self.assertTrue(any(row["digest"] == permit["digest"] for row in site_inbox))
        with self.control() as control:
            control_row = control.rows("control_dispositions")[0]
            self.assertEqual(control_row["kind"], "switch")
            self.assertEqual(control_row["receipt_digest"], receipt_msg["digest"])
            self.assertEqual(control_row["receipt_digest"], site_row["receipt_digest"])
            # Re-delivering the receipt after reopen stays idempotent.
            again = control.command("control-receive", {"message": receipt_msg})
            self.assertEqual(again["code"], "cutover_booked")
            self.assertEqual(len(control.rows("control_dispositions")), 1)

    def test_sender_process_exits_while_detached_bytes_remain_deliverable(self):
        self.build(accelerator=True)
        self.open_and_boot()
        self.report_to_control()
        repo = Path(__file__).resolve().parents[1]

        def cli(db_path, action, payload):
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "edgebundle", "--db", str(db_path),
                 "command", action, f"proc-{abs(hash((action, json.dumps(payload, sort_keys=True))))}",
                 json.dumps(payload)],
                cwd=repo, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode in (0, 2), True, proc.stderr)
            return json.loads(proc.stdout)

        def carrier_cli(sub, message=None):
            args = [sys.executable, "-B", "-m", "edgebundle", "--db", str(self.control_db),
                    "carrier", sub, str(self.spool)]
            if message is not None:
                args.append(json.dumps(message) if sub in ("dispatch", "verify") else message)
            proc = subprocess.run(args, cwd=repo, capture_output=True, text=True, check=False)
            return json.loads(proc.stdout)

        released = cli(self.control_db, "control-release-permit",
                       {"round": "round-1", "site": "ridge", "grant": "retain-1"})
        self.assertTrue(released["ok"], released)
        permit = cli(self.control_db, "control-outbox-message",
                     {"request_id": "permit-round-1"})["message"]
        # This sending process now ends; the bytes must be independently readable from the carrier.
        self.assertTrue(carrier_cli("dispatch", permit)["ok"])
        self.assertTrue(carrier_cli("verify", permit)["detached"])

        # A fresh control process starts and cannot write off the retain while unreachable.
        blocked = cli(self.control_db, "control-retain-now",
                      {"round": "round-1", "site": "ridge", "grant": "retain-1", "decision": "d-2"})
        self.assertEqual(blocked["code"], "grant_not_held")

        name = carrier_cli("pending")["pending"][0]
        delivered = carrier_cli("deliver", name)["message"]
        applied = cli(self.site_db, "site-receive", {"message": delivered})
        self.assertEqual(applied["code"], "trial_switch_applied")
        serving = cli(self.site_db, "site-serve", {"site": "ridge"})
        self.assertEqual(serving["service"], "service-b")
