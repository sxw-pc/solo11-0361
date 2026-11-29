"""Independent intake and materialization of release cartridges."""
import json

from .codec import absent, accepted, canonical, choice, demand, fields, key, number, row
from .content import (apply_delta, delta_entries, describe_tree, differences, fingerprint,
                      full_entries, manifest, tree_bytes)


def lookup_release(db, release):
    return row(db, "SELECT * FROM releases WHERE release = ?", (release,), "unknown_release", release=release)


def lookup_image(db, image):
    return row(db, """SELECT m.*, c.format, c.base, r.platform FROM materializations m
                      JOIN cartridges c USING (cartridge) JOIN releases r USING (release)
                      WHERE image = ?""", (image,), "unknown_image", image=image)


def image_tree(db, image):
    return [dict(item) for item in db.execute(
        "SELECT path, sha, bytes FROM image_files WHERE image = ? ORDER BY path", (image,))]


def image_contents(db, image):
    return dict(db.execute("SELECT path, content FROM image_files WHERE image = ?", (image,)))


def declare_release(db, request):
    r = fields(request, "release", "platform", "manifest")
    name, platform = key(r["release"]), key(r["platform"])
    expected = manifest(r["manifest"], minimum=1)
    absent(db, "SELECT 1 FROM releases WHERE release = ?", (name,), "release_exists")
    stamp, size = fingerprint(expected), tree_bytes(expected)
    db.execute("INSERT INTO releases VALUES (?, ?, ?, ?, ?)", (name, platform, canonical(expected), stamp, size))
    return accepted("release_declared", release=name, tree_hash=stamp, bytes=size)


def record_cartridge(db, request):
    r = fields(request, "cartridge", "target", "format", "entries", optional=("base", "uses"))
    name, target = key(r["cartridge"]), lookup_release(db, key(r["target"]))
    mode = choice(r["format"], "full", "delta")
    uses = number(r["uses"], minimum=0) if "uses" in r else None
    absent(db, "SELECT 1 FROM cartridges WHERE cartridge = ?", (name,), "cartridge_exists")
    if mode == "full":
        demand("base" not in r, "full_has_no_base")
        entries, base = full_entries(r["entries"]), None
    else:
        base = key(r.get("base"))
        source = lookup_release(db, base)
        demand(base != target["release"], "delta_self_base")
        demand(source["platform"] == target["platform"], "delta_platform_mismatch")
        entries = delta_entries(r["entries"])
    db.execute("INSERT INTO cartridges VALUES (?, ?, ?, ?, ?, ?)",
               (name, target["release"], base, mode, canonical(entries), uses))
    if uses is not None:
        db.execute("INSERT INTO entitlements(cartridge, total, held, consumed) VALUES (?, ?, 0, 0)",
                   (name, uses))
    return accepted("cartridge_recorded", cartridge=name, format=mode, base=base, target=target["release"],
                    uses=uses)


def materialize(db, request):
    r = fields(request, "image", "cartridge", optional=("base_image",))
    name, cartridge_id = key(r["image"]), key(r["cartridge"])
    absent(db, "SELECT 1 FROM materializations WHERE image = ?", (name,), "image_exists")
    cartridge = row(db, "SELECT * FROM cartridges WHERE cartridge = ?", (cartridge_id,), "unknown_cartridge")
    target = lookup_release(db, cartridge["target"])
    entries = json.loads(cartridge["entries"])
    if cartridge["format"] == "full":
        demand("base_image" not in r, "full_has_no_base_image")
        files = {entry["path"]: entry["content"] for entry in entries}
        base_image = None
    else:
        base_image = key(r.get("base_image"))
        source = lookup_image(db, base_image)
        demand(source["release"] == cartridge["base"], "wrong_base_release",
               expected=cartridge["base"], actual=source["release"])
        base_files = image_contents(db, base_image)
        expected_base = json.loads(lookup_release(db, cartridge["base"])["manifest"])
        demand(describe_tree(base_files) == expected_base, "base_bytes_inconsistent", image=base_image)
        files = apply_delta(base_files, entries)
    expected, observed = json.loads(target["manifest"]), describe_tree(files)
    demand(expected == observed, "result_manifest_mismatch", **differences(expected, observed))
    db.execute("INSERT INTO materializations VALUES (?, ?, ?, ?, ?, ?)",
               (name, cartridge_id, target["release"], base_image, target["tree_hash"], target["bytes"]))
    db.executemany("INSERT INTO image_files VALUES (?, ?, ?, ?, ?)",
                   [(name, e["path"], files[e["path"]], e["sha"], e["bytes"]) for e in observed])
    return accepted("image_materialized", image=name, release=target["release"], base_image=base_image,
                    tree_hash=target["tree_hash"], files=len(files), bytes=target["bytes"])


HANDLERS = {"declare-release": declare_release, "record-cartridge": record_cartridge, "materialize": materialize}
