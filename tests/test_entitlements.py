from edgebundle.demo import BASE, CANDIDATE
from edgebundle.store import snapshot
from tests.support import Bench


class EntitlementLedger(Bench):
    """Single-site entitlement lifecycle with shared media inventory (uses caps)."""

    def limited_catalog(self):
        # Every site needs its own v1 install; the scarce resources are the single v2 rights.
        self.release("v1", BASE)
        self.release("v2", CANDIDATE)
        self.full("v1", BASE, "v1-key", "base", uses=3)
        self.delta("v2", "v1", self._delta_changes(), "v2-delta-key", "delta", "base", uses=1)
        self.full("v2", CANDIDATE, "v2-full-key", "replacement", uses=1)

    @staticmethod
    def _delta_changes():
        from edgebundle.demo import delta
        return delta(BASE, CANDIDATE)

    def online(self, site):
        self.run_command("register-site", "site_registered", site=site, platform="arm64", quota=128)
        self.observe(1, 0, {}, site=site)
        self.install(f"{site}-v1", "base", BASE, site=site)
        self.observe(2, 1, BASE, site=site)

    def fresh_site(self, site):
        self.run_command("register-site", "site_registered", site=site, platform="arm64", quota=128)
        self.observe(1, 0, {}, site=site)

    def lot(self, cartridge):
        rows = [row for row in self.rows("entitlements") if row["cartridge"] == cartridge]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def assert_lot(self, cartridge, total, held, consumed):
        row = self.lot(cartridge)
        self.assertEqual((row["total"], row["held"], row["consumed"]), (total, held, consumed))
        self.assertEqual(row["total"] - row["held"] - row["consumed"],
                         total - held - consumed)

    def scan(self, site, revision, generation, previous):
        return self.run_command("scan-site", "inventory_current", site=site, generation=generation,
                                revision=revision, previous=previous)

    def test_uses_omitted_keeps_legacy_unlimited_behavior(self):
        self.catalog()
        self.register()
        self.start("a", "base")
        self.run_command("discard-stage", "stage_discarded", stage="a")
        self.start("b", "base")
        self.run_command("discard-stage", "stage_discarded", stage="b")
        self.assertEqual(self.rows("entitlements"), [])
        stages = {row["stage"]: row["entitlement_state"] for row in self.rows("stages")}
        self.assertEqual(stages, {"a": "unlimited", "b": "unlimited"})

    def test_zero_use_media_refuses_before_any_stage_row(self):
        self.release("v1", BASE)
        self.full("v1", BASE, "locked", "base", uses=0)
        self.register()
        refusal = self.start("a", "base", "entitlement_exhausted")
        self.assertEqual((refusal["total"], refusal["held"], refusal["consumed"]), (0, 0, 0))
        self.assertEqual(self.rows("stages"), [])

    def test_exhausted_pool_refuses_preinstall_and_leaves_no_record(self):
        self.limited_catalog()
        self.online("alpha")
        self.start("preinstall", "delta", site="alpha")
        self.assert_lot("v2-delta-key", 1, held=1, consumed=0)
        self.online("bravo")
        self.start("bravo-pre", "delta", "entitlement_exhausted", site="bravo")
        self.assertFalse(any(row["site"] == "bravo" and row["state"] != "activated"
                             for row in self.rows("stages")))

    def test_discard_returns_the_held_entitlement_for_reuse(self):
        self.limited_catalog()
        self.online("alpha")
        self.start("preinstall", "delta", site="alpha")
        self.copy("preinstall", CANDIDATE)
        self.verify("preinstall")
        self.run_command("discard-stage", "stage_discarded", stage="preinstall")
        self.assert_lot("v2-delta-key", 1, held=0, consumed=0)
        stage = next(row for row in self.rows("stages") if row["stage"] == "preinstall")
        self.assertEqual(stage["entitlement_state"], "released")
        # The returned entitlement is immediately reusable from another eligible site.
        self.fresh_site("bravo")
        self.full("v1", BASE, "v1-other", "other-base", uses=1)
        self.install("bravo-v1", "other-base", BASE, site="bravo")
        self.observe(2, 1, BASE, site="bravo")
        self.start("bravo-pre", "delta", site="bravo")
        self.assert_lot("v2-delta-key", 1, held=1, consumed=0)

    def test_activation_permanently_consumes_the_entitlement(self):
        self.limited_catalog()
        self.online("alpha")
        self.install("upgrade", "delta", CANDIDATE, site="alpha")
        self.assert_lot("v2-delta-key", 1, held=0, consumed=1)
        # A second image of the same scarce media shares the pool: the right stays spent forever,
        # even from another site that still has a qualifying v1 base.
        self.run_command("materialize", "image_materialized", image="delta-copy",
                         cartridge="v2-delta-key", base_image="base")
        self.online("bravo")
        self.start("bravo-delta", "delta-copy", "entitlement_exhausted", site="bravo")
        self.assertFalse(any(row["stage"] == "bravo-delta" for row in self.rows("stages")))
        # The v2 full media is an independent lot and still has its single right available.
        self.start("bravo-full", "replacement", site="bravo")
        self.assert_lot("v2-full-key", 1, held=1, consumed=0)
        self.assert_lot("v2-delta-key", 1, held=0, consumed=1)

    def test_rescan_returns_hold_while_keeping_the_preinstall_record(self):
        self.limited_catalog()
        self.online("alpha")
        self.start("v2-pre", "delta", site="alpha")
        self.copy("v2-pre", CANDIDATE)
        self.verify("v2-pre")
        self.assert_lot("v2-delta-key", 1, held=1, consumed=0)
        # An identical scan still advances the inventory revision and fences the open preinstall.
        self.scan("alpha", revision=3, generation=1, previous=2)
        self.assert_lot("v2-delta-key", 1, held=0, consumed=0)
        stage = next(row for row in self.rows("stages") if row["stage"] == "v2-pre")
        self.assertEqual((stage["state"], stage["entitlement_state"]), ("verified", "released"))
        # The old preinstall can no longer activate; the site still serves v1.
        self.activate("v2-pre", "stage_fence_stale")
        head = next(row for row in self.rows("site_heads") if row["site"] == "alpha")
        self.assertEqual((head["active"], head["generation"]), ("base", 1))
        # Another eligible v1 site claims the returned entitlement through the single-site entry.
        self.online("bravo")
        self.start("bravo-pre", "delta", site="bravo")
        self.assert_lot("v2-delta-key", 1, held=1, consumed=0)
        # Discarding alpha's stale preinstall returns nothing extra; a third site stays blocked.
        self.run_command("discard-stage", "stage_discarded", stage="v2-pre")
        self.assert_lot("v2-delta-key", 1, held=1, consumed=0)
        self.online("charlie")
        self.start("charlie-pre", "delta", "entitlement_exhausted", site="charlie")
        self.assertFalse(any(row["stage"] == "charlie-pre" for row in self.rows("stages")))

    def test_repeated_request_id_replays_the_decision_and_moves_entitlements_once(self):
        self.limited_catalog()
        self.online("alpha")
        payload = {"stage": "retry-pre", "site": "alpha", "image": "delta"}
        first = self.service.command("start-stage", "retry-1", payload)
        self.assertEqual(first["code"], "stage_opened")
        self.assert_lot("v2-delta-key", 1, held=1, consumed=0)
        replay = self.service.command("start-stage", "retry-1", payload)
        self.assertEqual(replay, first)
        self.assert_lot("v2-delta-key", 1, held=1, consumed=0)
        self.assertEqual(len([row for row in self.rows("stages") if row["stage"] == "retry-pre"]), 1)
        # The replay must not consume a second entitlement on discard.
        self.run_command("discard-stage", "stage_discarded", stage="retry-pre")
        self.assert_lot("v2-delta-key", 1, held=0, consumed=0)

    def test_observe_site_fence_also_releases_the_hold(self):
        self.limited_catalog()
        self.online("alpha")
        self.start("pre", "delta", site="alpha")
        self.assert_lot("v2-delta-key", 1, held=1, consumed=0)
        # A new observation (drift or not) fences the stage the same way a rescan does.
        self.observe(3, 1, {**BASE, "cfg/local": "south"}, "inventory_drift", site="alpha")
        self.assert_lot("v2-delta-key", 1, held=0, consumed=0)
        stage = next(row for row in self.rows("stages") if row["stage"] == "pre")
        self.assertEqual(stage["entitlement_state"], "released")
