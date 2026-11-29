#!/usr/bin/env python3
"""End-to-end CLI replay of the entitlement ledger and wave scenarios.

Run from the repository root:
    python3 -B tools/replay_entitlements.py
Every business step goes through the same `edgebundle` command entry the operator uses;
verification reads only the read-only snapshot projection, exactly like an auditor would.
"""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from edgebundle.content import describe_tree
from edgebundle.demo import BASE, CANDIDATE, delta, files


class Cli:
    def __init__(self, db):
        self.db = db
        self.seq = 0

    def command(self, action, payload):
        self.seq += 1
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "edgebundle", "--db", str(self.db),
             "command", action, f"req-{self.seq:03}", json.dumps(payload)],
            cwd=ROOT, capture_output=True, text=True, check=False)
        result = json.loads(proc.stdout)
        if not result.get("ok"):
            raise AssertionError(f"{action} refused: {result}")
        return result

    def snapshot(self, table):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "edgebundle", "--db", str(self.db),
             "snapshot", table], cwd=ROOT, capture_output=True, text=True, check=True)
        return json.loads(proc.stdout)

    def audit(self):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "edgebundle", "--db", str(self.db), "audit"],
            cwd=ROOT, capture_output=True, text=True, check=False)
        return json.loads(proc.stdout), proc.returncode


def declare_tree(cli, release, tree, platform="arm64"):
    cli.command("declare-release", {"release": release, "platform": platform,
                                    "manifest": describe_tree(tree)})


def full_media(cli, release, tree, cartridge, image, uses=None):
    payload = {"cartridge": cartridge, "target": release, "format": "full", "entries": files(tree)}
    if uses is not None:
        payload["uses"] = uses
    cli.command("record-cartridge", payload)
    cli.command("materialize", {"image": image, "cartridge": cartridge})


def delta_media(cli, target, base, changes, cartridge, image, base_image, uses):
    cli.command("record-cartridge", {"cartridge": cartridge, "target": target, "base": base,
                                     "format": "delta", "entries": changes, "uses": uses})
    cli.command("materialize", {"image": image, "cartridge": cartridge, "base_image": base_image})


def register(cli, site, quota=128):
    cli.command("register-site", {"site": site, "platform": "arm64", "quota": quota})
    cli.command("observe-site", {"site": site, "generation": 0, "revision": 1,
                                 "previous": None, "observed": []})


def install(cli, stage, site, image, tree):
    cli.command("start-stage", {"stage": stage, "site": site, "image": image})
    cli.command("copy-files", {"stage": stage, "files": files(tree)})
    cli.command("verify-stage", {"stage": stage})
    cli.command("activate", {"stage": stage})


def lot(cli, cartridge):
    rows = [row for row in cli.snapshot("entitlements") if row["cartridge"] == cartridge]
    assert len(rows) == 1, rows
    return rows[0]


def assert_lot(cli, cartridge, total, held, consumed):
    row = lot(cli, cartridge)
    actual = (row["total"], row["held"], row["consumed"])
    assert actual == (total, held, consumed), (cartridge, actual)
    available = row["total"] - row["held"] - row["consumed"]
    print(f"  ledger {cartridge}: total={total} held={held} consumed={consumed} available={available}")


def scenario_single_site(cli):
    print("scenario 1: single-site rescan returns the held entitlement")
    declare_tree(cli, "v1", BASE)
    declare_tree(cli, "v2", CANDIDATE)
    full_media(cli, "v1", BASE, "v1-key", "base", uses=3)
    delta_media(cli, "v2", "v1", delta(BASE, CANDIDATE), "v2-delta-key", "delta", "base", uses=1)
    full_media(cli, "v2", CANDIDATE, "v2-full-key", "replacement", uses=1)
    for site in ("alpha", "bravo", "charlie"):
        register(cli, site)
        install(cli, f"{site}-v1", site, "base", BASE)
        cli.command("observe-site", {"site": site, "generation": 1, "revision": 2,
                                     "previous": 1, "observed": describe_tree(BASE)})
    cli.command("start-stage", {"stage": "alpha-v2", "site": "alpha", "image": "delta"})
    cli.command("copy-files", {"stage": "alpha-v2", "files": files(CANDIDATE)})
    cli.command("verify-stage", {"stage": "alpha-v2"})
    assert_lot(cli, "v2-delta-key", 1, held=1, consumed=0)
    # Identical bytes, but scan-site still advances the inventory revision.
    scan = cli.command("scan-site", {"site": "alpha", "generation": 1, "revision": 3, "previous": 2})
    assert scan["code"] == "inventory_current", scan
    assert_lot(cli, "v2-delta-key", 1, held=0, consumed=0)
    stage = next(row for row in cli.snapshot("stages") if row["stage"] == "alpha-v2")
    assert (stage["state"], stage["entitlement_state"]) == ("verified", "released"), stage
    # The stale preinstall cannot activate; alpha still serves v1.
    stale = subprocess.run(
        [sys.executable, "-B", "-m", "edgebundle", "--db", str(cli.db),
         "command", "activate", "req-stale", json.dumps({"stage": "alpha-v2"})],
        cwd=ROOT, capture_output=True, text=True)
    refusal = json.loads(stale.stdout)
    assert refusal["code"] == "stage_fence_stale", refusal
    head = next(row for row in cli.snapshot("site_heads") if row["site"] == "alpha")
    assert (head["active"], head["generation"]) == ("base", 1), head
    # bravo claims the returned entitlement through the single-site entry.
    cli.command("start-stage", {"stage": "bravo-v2", "site": "bravo", "image": "delta"})
    assert_lot(cli, "v2-delta-key", 1, held=1, consumed=0)
    # Discarding alpha's stale preinstall returns nothing extra; charlie stays blocked.
    cli.command("discard-stage", {"stage": "alpha-v2"})
    assert_lot(cli, "v2-delta-key", 1, held=1, consumed=0)
    blocked = subprocess.run(
        [sys.executable, "-B", "-m", "edgebundle", "--db", str(cli.db),
         "command", "start-stage", "req-block",
         json.dumps({"stage": "charlie-v2", "site": "charlie", "image": "delta"})],
        cwd=ROOT, capture_output=True, text=True)
    assert json.loads(blocked.stdout)["code"] == "entitlement_exhausted", blocked.stdout
    assert not any(row["stage"] == "charlie-v2" for row in cli.snapshot("stages"))
    print("  OK: one available right after rescan, record retained, no third start")


def scenario_wave(cli):
    print("scenario 2: one wave starts both sites by giving alpha the delta media")
    declare_tree(cli, "w1", BASE)
    declare_tree(cli, "w2", CANDIDATE)
    full_media(cli, "w1", BASE, "w1-key", "w-base", uses=2)
    full_media(cli, "w2", CANDIDATE, "w2-full", "w-replacement", uses=1)
    delta_media(cli, "w2", "w1", delta(BASE, CANDIDATE), "w2-delta", "w-delta", "w-base", uses=1)
    register(cli, "wave-alpha")
    install(cli, "alpha-base", "wave-alpha", "w-base", BASE)
    cli.command("observe-site", {"site": "wave-alpha", "generation": 1, "revision": 2,
                                 "previous": 1, "observed": describe_tree(BASE)})
    register(cli, "wave-bravo")
    wave = cli.command("start-release-wave", {
        "release": "w2", "candidates": ["w-replacement", "w-delta"],
        "pairs": [{"site": "wave-alpha", "stage": "alpha-wave"},
                  {"site": "wave-bravo", "stage": "bravo-wave"}]})
    plan = {row["site"]: (row["cartridge"], row["image"]) for row in wave["started"]}
    assert plan == {"wave-alpha": ("w2-delta", "w-delta"),
                    "wave-bravo": ("w2-full", "w-replacement")}, plan
    assert wave["not_started"] == [], wave
    assert_lot(cli, "w2-full", 1, held=1, consumed=0)
    assert_lot(cli, "w2-delta", 1, held=1, consumed=0)
    held_stages = [row for row in cli.snapshot("stages")
                   if row["stage"] in {"alpha-wave", "bravo-wave"} and row["state"] == "writing"]
    assert {row["stage"] for row in held_stages} == {"alpha-wave", "bravo-wave"}, held_stages
    print("  OK: two actual holds visible in the snapshot, both sites started")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "replay.sqlite"
        cli = Cli(db)
        scenario_single_site(cli)
        scenario_wave(cli)
        report, status = cli.audit()
        assert status == 0 and report["verified"], report
        print(f"audit verified: {report['commands']} commands replayed, "
              f"{len(report['business_projections'])} projections match")
    print("replay complete")


if __name__ == "__main__":
    main()
