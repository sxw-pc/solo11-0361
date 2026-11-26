from itertools import permutations

from edgebundle.content import apply_delta, describe_tree
from edgebundle.demo import BASE, CANDIDATE, delta, files
from tests.support import Bench


class Catalog(Bench):
    def test_independent_release_and_cartridge_then_exact_delta_with_removal(self):
        self.release("v1", BASE)
        self.release("v2", CANDIDATE)
        self.full("v1", BASE, "factory", "base")
        command = self.delta("v2", "v1", list(reversed(delta(BASE, CANDIDATE))), "edits", "next", "base")
        self.assertEqual(command["bytes"], 22)
        observed = {row["path"]: row["content"] for row in self.rows("image_files") if row["image"] == "next"}
        self.assertEqual(CANDIDATE, observed)
        self.assertEqual(self.rows("sites"), [])

    def test_corrupt_before_digest_and_wrong_release_are_independent_failures(self):
        self.catalog()
        changes = delta(BASE, CANDIDATE)
        changes[0]["before"] = "1" * 64
        result = self.delta("v2", "v1", changes, "broken", "bad", "base", "delta_precondition_failed")
        self.assertEqual(result["path"], "bin/agent")
        self.run_command("materialize", "wrong_base_release", image="bad-again", cartridge="v2-key",
                         base_image="replacement")
        self.assertEqual({e["image"] for e in self.rows("materializations")}, {"base", "delta", "replacement"})
        self.assertEqual(len(self.rows("image_files")), 9)

    def test_target_manifest_rejects_missing_deletion_and_unrequested_addition(self):
        self.catalog()
        unchanged_old = [op for op in delta(BASE, CANDIDATE) if op["op"] != "delete"]
        outcome = self.delta("v2", "v1", unchanged_old, "no-delete", "bad", "base", "result_manifest_mismatch")
        self.assertEqual(outcome["extra"], ["old/manual"])
        self.run_command("record-cartridge", "cartridge_recorded", cartridge="partial", target="v2",
                         format="full", entries=files({"cfg/local": CANDIDATE["cfg/local"]}))
        result = self.run_command("materialize", "result_manifest_mismatch", image="partial", cartridge="partial")
        self.assertEqual(result["missing"], ["bin/agent", "cfg/mode"])

    def test_manifest_rejects_nonportable_names_aliases_and_tree_collisions(self):
        for invalid in ("../leaf", "bin//leaf", "cfg/CON.ini", "cfg/aux.ini", "cfg/name.", "C:/leaf", "x\\leaf"):
            with self.subTest(path=invalid):
                self.run_command("declare-release", "invalid_path", release="unsafe", platform="arm64",
                                 manifest=describe_tree({invalid: "x"}))
        self.run_command("declare-release", "file_directory_collision", release="collision", platform="arm64",
                         manifest=describe_tree({"cfg": "a", "cfg/local": "b"}))
        self.assertEqual(self.rows("releases"), [])

    def test_delta_preconditions_use_original_snapshot_across_file_to_directory_changes(self):
        start = {"cfg": "old", "x": "stable"}
        finish = {"cfg/part": "new", "x": "stable", "empty": ""}
        changes = delta(start, finish)
        for order in permutations(changes):
            self.assertEqual(apply_delta(start, order), finish)
            self.assertEqual(start, {"cfg": "old", "x": "stable"})
        self.release("before", start)
        self.release("after", finish)
        self.full("before", start, "disk", "origin")
        self.delta("after", "before", changes, "patch", "result", "origin")

    def test_byte_size_and_encoding_are_checked(self):
        result = self.release("utf8", {"hello": chr(0x5C71) + chr(10)})
        self.assertEqual(result["bytes"], 4)
        self.run_command("record-cartridge", "invalid_content_encoding", cartridge="bad", target="utf8",
                         format="full", entries=[{"path": "hello", "content": chr(0xD800)}])
        self.run_command("record-cartridge", "content_too_large", cartridge="huge", target="utf8",
                         format="full", entries=files({"hello": chr(0x5C71) * 30000}))

    def test_base_content_is_reverified_even_when_release_identity_matches(self):
        self.catalog()
        self.db.execute("UPDATE image_files SET content = 'wrong' WHERE image = 'base' AND path = 'cfg/local'")
        self.run_command("materialize", "base_bytes_inconsistent", image="must-refuse", cartridge="v2-key", base_image="base")

    def test_delta_edge_cannot_cross_platforms_or_repeat_a_path(self):
        self.release("base", BASE)
        self.release("foreign", CANDIDATE, platform="amd64")
        self.release("next", CANDIDATE)
        edits = delta(BASE, CANDIDATE)
        self.run_command("record-cartridge", "delta_platform_mismatch", cartridge="bad", target="foreign",
                         base="base", format="delta", entries=edits)
        self.run_command("record-cartridge", "duplicate_member", cartridge="dup", target="next",
                         base="base", format="delta", entries=edits + edits[:1])
