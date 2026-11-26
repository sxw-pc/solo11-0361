from edgebundle.content import describe_tree
from edgebundle.demo import BASE, CANDIDATE
from tests.support import Bench


class Inventory(Bench):
    def test_site_facts_have_independent_revision_chain_and_drift_details(self):
        self.register()
        drift = self.observe(2, 0, {"tmp/setup": "unexpected"}, "inventory_drift")
        self.assertEqual(drift["extra"], ["tmp/setup"])
        self.run_command("observe-site", "inventory_revision_conflict", site="ridge", generation=0,
                         revision=3, previous=1, observed=[])
        self.observe(3, 0, {})
        self.assertEqual([row["previous"] for row in self.rows("inventories")], [None, 1, 2])
        self.assertEqual(self.rows("materializations"), [])

    def test_observations_must_follow_generation_and_active_pointer_does_not_infer_inventory(self):
        self.installed_base()
        self.install("upgrade", "delta", CANDIDATE)
        self.run_command("observe-site", "stale_inventory_generation", site="ridge", generation=1,
                         revision=3, previous=2, observed=describe_tree(BASE))
        self.start("another", "base", "fresh_inventory_required")
        self.observe(3, 2, CANDIDATE)
        self.start("another", "base")

    def test_platform_and_capacity_are_checked_against_independent_inventory(self):
        self.catalog()
        self.register(site="low", quota=22)
        self.register(site="foreign", platform="amd64")
        self.start("wrong", "base", "platform_mismatch", site="foreign")
        self.observe(2, 0, {"other": "x"}, "inventory_drift", site="low")
        result = self.start("base", "base", "staging_capacity_exceeded", site="low")
        self.assertEqual((result["required"], result["quota"]), (23, 22))
        self.observe(3, 0, {}, site="low")
        self.assertEqual(self.start("base", "base", site="low")["required_bytes"], 22)

    def test_existing_fallback_stays_charged_during_the_next_stage(self):
        self.installed_base(quota=60)
        self.install("v2", "delta", CANDIDATE)
        self.observe(3, 2, CANDIDATE)
        self.release("third", {"payload": "x" * 17})
        self.full("third", {"payload": "x" * 17}, "third-disk", "third")
        report = self.start("third", "third", "staging_capacity_exceeded")
        self.assertEqual(report["required"], 61)

    def test_empty_device_cannot_admit_delta_even_with_catalog_base(self):
        self.catalog()
        self.register()
        denial = self.start("update", "delta", "site_base_release_mismatch")
        self.assertEqual((denial["active"], denial["required"]), (None, "v1"))
        self.start("update", "replacement")
