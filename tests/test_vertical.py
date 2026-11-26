from edgebundle.demo import BASE, CANDIDATE
from tests.support import Bench


class InstallPaths(Bench):
    def test_materialized_delta_blocked_by_drift_then_partial_copy_recovers(self):
        self.installed_base()
        self.observe(3, 1, {**BASE, "cfg/local": "tamper"}, "inventory_drift")
        rejected = self.start("upgrade", "delta", "site_base_inventory_mismatch")
        self.assertEqual(rejected["changed"], ["cfg/local"])
        self.observe(4, 1, BASE)
        self.start("upgrade", "delta")
        self.copy("upgrade", {"bin/agent": "bad"})
        result = self.verify("upgrade", "stage_readback_failed")
        self.assertEqual(result["changed"], ["bin/agent"])
        self.assertEqual(result["missing"], ["cfg/local", "cfg/mode"])
        self.activate("upgrade", "stage_unverified")
        self.assertEqual(self.rows("site_heads")[0]["active"], "base")
        self.copy("upgrade", CANDIDATE)
        self.assertEqual(self.verify("upgrade")["attempt"], 2)
        activated = self.activate("upgrade")
        self.assertEqual((activated["image"], activated["fallback"], activated["generation"]), ("delta", "base", 2))
        self.assertEqual([e["passed"] for e in self.rows("readbacks") if e["stage"] == "upgrade"], [0, 1])

    def test_new_inventory_fences_verified_copy_then_new_stage_cuts_over(self):
        self.installed_base()
        self.start("stale", "delta")
        self.copy("stale", CANDIDATE)
        self.verify("stale")
        self.observe(3, 1, BASE)
        self.activate("stale", "stage_fence_stale")
        self.start("fresh", "delta", "site_has_open_stage")
        self.run_command("discard-stage", "stage_discarded", stage="stale")
        self.assertFalse(any(e["stage"] == "stale" for e in self.rows("stage_files")))
        self.install("fresh", "delta", CANDIDATE)
        self.assertEqual([e["cause"] for e in self.rows("activations")], ["deploy-1", "fresh"])

    def test_full_replacement_preserves_only_independently_verified_fallback(self):
        self.installed_base()
        self.observe(3, 1, {**BASE, "old/manual": "short"}, "inventory_drift")
        self.start("strict", "delta", "site_base_inventory_mismatch")
        activated = self.install("full", "replacement", CANDIDATE)
        self.assertIsNone(activated["fallback"])
        self.observe(4, 2, CANDIDATE)
        self.grant("restore", "recovery-desk", "restore")
        self.run_command("resolve-recovery", "no_verified_fallback", decision="incident", site="ridge",
                         generation=2, operator="tech", grant="restore")
        self.assertEqual(self.rows("site_heads")[0]["active"], "replacement")

    def test_failed_copy_does_not_commit_valid_prefix_or_grow_past_reservation(self):
        self.installed_base()
        self.start("upgrade", "delta")
        self.copy("upgrade", {"bin/agent": "x", "tmp/alien": "x"}, "path_not_in_candidate")
        self.copy("upgrade", {"bin/agent": "x" * 11}, "staged_file_exceeds_reservation")
        self.assertFalse(any(e["stage"] == "upgrade" for e in self.rows("stage_files")))
        self.copy("upgrade", CANDIDATE)
        self.verify("upgrade")
        self.copy("upgrade", {"bin/agent": "new"}, "stage_not_writable")

    def test_recovery_scope_and_freshness_prevent_cross_branch_reuse(self):
        self.installed_base()
        self.install("v2", "delta", CANDIDATE)
        self.observe(3, 2, CANDIDATE)
        self.grant("retain", "recovery-desk", "bad", expected="wrong_recovery_authority")
        self.grant("restore", "recovery-desk", "restore")
        payload = {"decision": "incident", "site": "ridge", "generation": 2, "grant": "restore"}
        self.run_command("resolve-recovery", "recovery_scope_mismatch", **payload, operator="other")
        result = self.run_command("resolve-recovery", "fallback_restored", **payload, operator="tech")
        self.assertEqual((result["visible"], result["generation"]), ("base", 3))
        self.run_command("resolve-recovery", "recovery_generation_stale", **payload, operator="tech")
        self.assertEqual(len(self.rows("recoveries")), 1)
