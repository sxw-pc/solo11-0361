"""Synthetic cartridge failures and a site install that recovers in place."""
from .content import describe_tree, describe
from .store import snapshot

BASE = {"bin/agent": "base-agent", "cfg/local": "north", "old/manual": "retired"}
CANDIDATE = {"bin/agent": "next-agent", "cfg/local": "north", "cfg/mode": "offline"}


def files(contents):
    return [{"path": path, "content": value} for path, value in sorted(contents.items())]


def delta(before, after):
    edits = []
    for path in sorted(before.keys() | after.keys()):
        if before.get(path) == after.get(path):
            continue
        previous = describe(before[path])["sha"] if path in before else None
        change = {"path": path, "before": previous, "op": "put" if path in after else "delete"}
        if path in after:
            change["content"] = after[path]
        edits.append(change)
    return edits


def demo(service):
    timeline = []

    def run(action, expected, **request):
        result = service.command(action, f"demo-{len(timeline) + 1:02}", request)
        if result["code"] != expected:
            raise ValueError(f"{action} expected {expected}: {result}")
        timeline.append({"action": action, **result})

    run("declare-release", "release_declared", release="v1", platform="arm64", manifest=describe_tree(BASE))
    run("declare-release", "release_declared", release="v2", platform="arm64", manifest=describe_tree(CANDIDATE))
    run("record-cartridge", "cartridge_recorded", cartridge="factory", target="v1", format="full", entries=files(BASE))
    run("materialize", "image_materialized", image="factory-image", cartridge="factory")
    bad = delta(BASE, CANDIDATE)
    bad[0]["before"] = "0" * 64
    run("record-cartridge", "cartridge_recorded", cartridge="bad-delta", target="v2", base="v1", format="delta", entries=bad)
    run("materialize", "delta_precondition_failed", image="bad-image", cartridge="bad-delta", base_image="factory-image")
    run("record-cartridge", "cartridge_recorded", cartridge="update", target="v2", base="v1", format="delta", entries=delta(BASE, CANDIDATE))
    run("materialize", "image_materialized", image="update-image", cartridge="update", base_image="factory-image")
    run("register-site", "site_registered", site="ridge", platform="arm64", quota=128)
    run("observe-site", "inventory_current", site="ridge", generation=0, revision=1, previous=None, observed=[])
    run("start-stage", "stage_opened", stage="bootstrap", site="ridge", image="factory-image")
    run("copy-files", "stage_copied", stage="bootstrap", files=files(BASE))
    run("verify-stage", "stage_verified", stage="bootstrap")
    run("activate", "release_activated", stage="bootstrap")
    run("observe-site", "inventory_drift", site="ridge", generation=1, revision=2, previous=1,
        observed=describe_tree({**BASE, "cfg/local": "south"}))
    run("start-stage", "site_base_inventory_mismatch", stage="upgrade", site="ridge", image="update-image")
    run("observe-site", "inventory_current", site="ridge", generation=1, revision=3, previous=2, observed=describe_tree(BASE))
    run("start-stage", "stage_opened", stage="upgrade", site="ridge", image="update-image")
    run("copy-files", "stage_copied", stage="upgrade", files=files({**CANDIDATE, "bin/agent": "bad!-agent"}))
    run("verify-stage", "stage_readback_failed", stage="upgrade")
    run("activate", "stage_unverified", stage="upgrade")
    run("copy-files", "stage_copied", stage="upgrade", files=files({"bin/agent": CANDIDATE["bin/agent"]}))
    run("verify-stage", "stage_verified", stage="upgrade")
    run("activate", "release_activated", stage="upgrade")
    run("observe-site", "inventory_current", site="ridge", generation=2, revision=4, previous=3, observed=describe_tree(CANDIDATE))
    run("authorize-recovery", "recovery_authorized", grant="local-continuity", site="ridge", generation=2,
        operator="tech", route="retain", issuer="continuity-desk")
    run("resolve-recovery", "release_retained", decision="close-incident", site="ridge", generation=2,
        operator="tech", grant="local-continuity")
    return {"timeline": timeline, "site_heads": snapshot(service.db, "site_heads")}
