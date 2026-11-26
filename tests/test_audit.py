from contextlib import closing
import shutil
import sqlite3

from edgebundle.audit import audit
from edgebundle.codec import Refusal
from edgebundle.demo import demo
from edgebundle.store import read_only, snapshot
from tests.support import Bench


class Ledger(Bench):
    durable = False
    def test_audit_and_snapshot_readonly_and_detect_each_independent_corruption(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        temp = self.enterContext(TemporaryDirectory())
        self.path = Path(temp) / "ledger.sqlite"
        demo(self.service)
        with closing(sqlite3.connect(self.path)) as disk:
            self.db.backup(disk)
        original = self.path.read_bytes()
        with read_only(self.path) as reader:
            self.assertEqual(snapshot(reader, "site_heads")[0]["active"], "update-image")
            report = audit(reader)
            self.assertTrue(report["verified"], report)
            self.assertGreaterEqual(len(report["business_projections"]), 3)
            with self.assertRaises(sqlite3.OperationalError):
                reader.execute("DELETE FROM sites")
        self.assertEqual(self.path.read_bytes(), original)
        probes = {
            "cartridge": ("DELETE FROM cartridges", "projection", "cartridges"),
            "inventory": ("DELETE FROM inventories", "projection", "inventories"),
            "readback": ("DELETE FROM readbacks", "projection", "readbacks"),
            "input": ("DELETE FROM command_journal WHERE seq=1", "journal_gap", None),
            "output": ("UPDATE command_journal SET outcome='{}' WHERE seq=1", "archived_decision", None),
            "tail": ("DELETE FROM command_journal WHERE seq=(SELECT MAX(seq) FROM command_journal)", "projection", "journal_head"),
        }
        for name, (sql, kind, table) in probes.items():
            with self.subTest(name=name):
                altered = self.path.with_name(name + ".sqlite")
                shutil.copyfile(self.path, altered)
                with closing(sqlite3.connect(altered)) as writable:
                    writable.execute(sql)
                    writable.commit()
                with read_only(altered) as reader:
                    report = audit(reader)
                self.assertFalse(report["verified"])
                self.assertTrue(any(e["kind"] == kind and (not table or e.get("table") == table)
                                    for e in report["differences"]), report)

    def test_retry_keeps_original_refusal_after_new_state_and_rejects_payload_change(self):
        attempt = {"stage": "stage", "image": "base", "site": "ridge"}
        first = self.service.command("start-stage", "first", attempt)
        self.assertEqual(first["code"], "unknown_site")
        self.catalog()
        self.register()
        self.assertEqual(self.service.command("start-stage", "first", attempt), first)
        with self.assertRaises(Refusal) as error:
            self.service.command("start-stage", "first", {**attempt, "image": "replacement"})
        self.assertEqual(error.exception.result["code"], "request_id_conflict")
        self.start("stage", "base")
        self.assertEqual(len([e for e in self.rows("command_journal") if e["request_id"] == "first"]), 1)
