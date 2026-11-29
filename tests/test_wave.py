from edgebundle.demo import BASE, CANDIDATE, delta
from tests.support import Bench


class ReleaseWave(Bench):
    """Batch start-release-wave planning under shared media entitlements."""

    def arm64_catalog(self):
        self.release("v1", BASE)
        self.release("v2", CANDIDATE)
        self.full("v1", BASE, "v1-key", "base", uses=3)
        # Full candidate listed first; each v2 media has exactly one available entitlement.
        self.full("v2", CANDIDATE, "v2-full-key", "replacement", uses=1)
        self.delta("v2", "v1", delta(BASE, CANDIDATE), "v2-delta-key", "delta", "base", uses=1)

    def online(self, site):
        self.run_command("register-site", "site_registered", site=site, platform="arm64", quota=128)
        self.observe(1, 0, {}, site=site)
        self.install(f"{site}-v1", "base", BASE, site=site)
        self.observe(2, 1, BASE, site=site)

    def blank(self, site):
        self.run_command("register-site", "site_registered", site=site, platform="arm64", quota=128)
        self.observe(1, 0, {}, site=site)

    def wave(self, candidates, pairs, expected="release_wave_opened", request=None):
        payload = {"release": "v2", "candidates": candidates, "pairs": pairs}
        if request is None:
            return self.run_command("start-release-wave", expected, **payload)
        outcome = self.service.command("start-release-wave", request, payload)
        self.assertEqual(expected, outcome["code"], outcome)
        return outcome

    def lot(self, cartridge):
        return next(row for row in self.rows("entitlements") if row["cartridge"] == cartridge)

    def assert_lot(self, cartridge, total, held, consumed):
        row = self.lot(cartridge)
        self.assertEqual((row["total"], row["held"], row["consumed"]), (total, held, consumed))

    def test_one_batch_favors_delta_for_the_upgrade_site_so_both_sites_start(self):
        self.arm64_catalog()
        self.online("alpha")
        self.blank("bravo")
        result = self.wave(["replacement", "delta"],
                           [{"site": "alpha", "stage": "alpha-wave"},
                            {"site": "bravo", "stage": "bravo-wave"}])
        self.assertEqual([row["site"] for row in result["started"]], ["alpha", "bravo"])
        plan = {row["site"]: (row["cartridge"], row["image"]) for row in result["started"]}
        # Naive first-candidate greed would give the only full right to alpha and strand bravo.
        self.assertEqual(plan["alpha"], ("v2-delta-key", "delta"))
        self.assertEqual(plan["bravo"], ("v2-full-key", "replacement"))
        self.assertEqual(result["not_started"], [])
        self.assert_lot("v2-full-key", 1, held=1, consumed=0)
        self.assert_lot("v2-delta-key", 1, held=1, consumed=0)
        stages = {row["stage"]: row for row in self.rows("stages")}
        self.assertEqual(stages["alpha-wave"]["image"], "delta")
        self.assertEqual(stages["bravo-wave"]["image"], "replacement")
        self.assertTrue(all(row["entitlement_state"] == "held"
                            for row in stages.values() if row["state"] == "writing"))

    def test_two_batches_follow_the_reproducible_prefer_delta_principle(self):
        self.arm64_catalog()
        self.online("alpha")
        self.blank("bravo")
        # First batch: alpha alone. Delta ranks ahead of full, so alpha takes the delta right.
        first = self.wave(["replacement", "delta"], [{"site": "alpha", "stage": "alpha-wave"}],
                          request="wave-1")
        self.assertEqual([row["site"] for row in first["started"]], ["alpha"])
        self.assertEqual(first["started"][0]["cartridge"], "v2-delta-key")
        self.assert_lot("v2-delta-key", 1, held=1, consumed=0)
        self.assert_lot("v2-full-key", 1, held=0, consumed=0)
        # Second batch: bravo can only use full media and still starts.
        second = self.wave(["replacement", "delta"], [{"site": "bravo", "stage": "bravo-wave"}],
                           request="wave-2")
        self.assertEqual([row["site"] for row in second["started"]], ["bravo"])
        self.assertEqual(second["started"][0]["cartridge"], "v2-full-key")
        self.assertEqual(second["not_started"], [])
        self.assert_lot("v2-full-key", 1, held=1, consumed=0)

    def test_two_batches_full_first_strands_the_second_delta_only_site(self):
        # Mirror scenario with only a full right left for bravo: once alpha takes full media,
        # the surviving delta right is unusable for a site without a qualifying base.
        self.arm64_catalog()
        self.online("alpha")
        self.blank("bravo")
        # Force the full assignment by removing the delta candidate from alpha's first batch.
        first = self.wave(["replacement"], [{"site": "alpha", "stage": "alpha-wave"}], request="wave-a")
        self.assertEqual(first["started"][0]["cartridge"], "v2-full-key")
        self.assert_lot("v2-full-key", 1, held=1, consumed=0)
        second = self.wave(["replacement", "delta"],
                           [{"site": "bravo", "stage": "bravo-wave"}], request="wave-b")
        self.assertEqual(second["started"], [])
        self.assertEqual(second["not_started"], [{"site": "bravo", "stage": "bravo-wave"}])
        # Unstarted sites leave no preinstall record and consume no entitlement.
        self.assertFalse(any(row["stage"] == "bravo-wave" for row in self.rows("stages")))
        self.assert_lot("v2-delta-key", 1, held=0, consumed=0)

    def test_not_started_sites_include_ineligible_and_understocked_choices(self):
        self.arm64_catalog()
        self.online("alpha")
        self.blank("bravo")
        self.run_command("register-site", "site_registered", site="foreign", platform="amd64", quota=128)
        self.observe(1, 0, {}, site="foreign")
        # Consume both v2 rights with the two eligible sites first.
        self.wave(["replacement", "delta"],
                  [{"site": "alpha", "stage": "a"}, {"site": "bravo", "stage": "b"}], request="wave-full")
        result = self.wave(["replacement", "delta"],
                           [{"site": "alpha", "stage": "a2"},
                            {"site": "bravo", "stage": "b2"},
                            {"site": "foreign", "stage": "f2"}], request="wave-empty")
        self.assertEqual(result["started"], [])
        self.assertEqual(result["not_started"],
                         [{"site": "alpha", "stage": "a2"},
                          {"site": "bravo", "stage": "b2"},
                          {"site": "foreign", "stage": "f2"}])
        self.assertFalse(any(row["stage"] in {"a2", "b2", "f2"} for row in self.rows("stages")))

    def test_capacity_gate_is_evaluated_per_site_inside_the_batch(self):
        self.arm64_catalog()
        self.run_command("register-site", "site_registered", site="tight", platform="arm64", quota=1)
        self.observe(1, 0, {}, site="tight")
        self.online("alpha")
        result = self.wave(["replacement", "delta"],
                           [{"site": "tight", "stage": "tight-wave"},
                            {"site": "alpha", "stage": "alpha-wave"}])
        self.assertEqual([row["site"] for row in result["started"]], ["alpha"])
        self.assertEqual(result["not_started"], [{"site": "tight", "stage": "tight-wave"}])

    def test_wave_rejects_duplicate_or_malformed_inputs_without_opening_anything(self):
        self.arm64_catalog()
        self.online("alpha")
        self.blank("bravo")
        self.wave(["replacement", "replacement"],
                  [{"site": "alpha", "stage": "a"}], "duplicate_member")
        self.wave(["replacement"],
                  [{"site": "alpha", "stage": "a"}, {"site": "alpha", "stage": "b"}], "duplicate_member")
        self.wave(["replacement"],
                  [{"site": "alpha", "stage": "a"}, {"site": "bravo", "stage": "a"}], "duplicate_member")
        self.wave([], [{"site": "alpha", "stage": "a"}], "invalid_list_size")
        self.wave(["replacement"], [], "invalid_list_size")
        self.wave(["replacement"], [{"site": "alpha", "stage": "a"},
                                    {"site": "bravo", "stage": "b"},
                                    {"site": "alpha", "stage": "c"}], "duplicate_member")
        self.assertEqual([row for row in self.rows("stages") if row["state"] == "writing"], [])

    def test_wave_rejects_foreign_release_candidates_and_unknown_keys(self):
        self.arm64_catalog()
        self.online("alpha")
        self.wave(["base"], [{"site": "alpha", "stage": "a"}], "wave_wrong_release")
        self.wave(["ghost"], [{"site": "alpha", "stage": "a"}], "unknown_image")
        self.run_command("start-release-wave", "unknown_release",
                         **{"release": "v9", "candidates": ["replacement"],
                            "pairs": [{"site": "alpha", "stage": "a"}]})
        self.run_command("start-release-wave", "unknown_site",
                         **{"release": "v2", "candidates": ["replacement"],
                            "pairs": [{"site": "ghost", "stage": "a"}]})

    def test_wave_request_id_is_idempotent_and_holds_entitlements_once(self):
        self.arm64_catalog()
        self.online("alpha")
        self.blank("bravo")
        payload = {"release": "v2", "candidates": ["replacement", "delta"],
                   "pairs": [{"site": "alpha", "stage": "a"}, {"site": "bravo", "stage": "b"}]}
        first = self.service.command("start-release-wave", "wave-idem", payload)
        replay = self.service.command("start-release-wave", "wave-idem", payload)
        self.assertEqual(first, replay)
        self.assert_lot("v2-full-key", 1, held=1, consumed=0)
        self.assert_lot("v2-delta-key", 1, held=1, consumed=0)
        self.assertEqual(len([row for row in self.rows("stages") if row["state"] == "writing"]), 2)

    def test_site_with_an_open_stage_is_skipped_inside_the_batch(self):
        self.arm64_catalog()
        self.online("alpha")
        self.blank("bravo")
        # alpha already holds an open single-site preinstall, so the wave cannot open another there.
        self.start("alpha-open", "delta", site="alpha")
        result = self.wave(["replacement", "delta"],
                           [{"site": "alpha", "stage": "alpha-wave"},
                            {"site": "bravo", "stage": "bravo-wave"}])
        self.assertEqual([row["site"] for row in result["started"]], ["bravo"])
        self.assertEqual(result["not_started"], [{"site": "alpha", "stage": "alpha-wave"}])
        self.assertFalse(any(row["stage"] == "alpha-wave" for row in self.rows("stages")))

    def test_wave_stages_follow_the_normal_activation_and_discard_lifecycle(self):
        self.arm64_catalog()
        self.online("alpha")
        self.blank("bravo")
        self.wave(["replacement", "delta"],
                  [{"site": "alpha", "stage": "alpha-wave"},
                   {"site": "bravo", "stage": "bravo-wave"}], request="wave-life")
        # Discard bravo's full preinstall: its right returns to the pool.
        self.run_command("discard-stage", "stage_discarded", stage="bravo-wave")
        self.assert_lot("v2-full-key", 1, held=0, consumed=0)
        # Activate alpha's delta preinstall: its right is permanently consumed.
        self.copy("alpha-wave", CANDIDATE)
        self.verify("alpha-wave")
        self.activate("alpha-wave")
        self.assert_lot("v2-delta-key", 1, held=0, consumed=1)
        activated = next(row for row in self.rows("stages") if row["stage"] == "alpha-wave")
        self.assertEqual((activated["state"], activated["entitlement_state"]),
                         ("activated", "consumed"))
        # The returned full right is now reusable.
        self.blank("charlie")
        self.start("charlie-full", "replacement", site="charlie")
        self.assert_lot("v2-full-key", 1, held=1, consumed=0)
