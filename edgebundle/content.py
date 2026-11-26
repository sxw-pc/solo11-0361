"""Portable file names, exact UTF-8 bytes, and canonical release trees."""
from hashlib import sha256
import re

from .codec import demand, digest, fields, number, sequence, unique

MAX_FILES = 128
MAX_FILE_BYTES = 65_536
SEGMENT = re.compile(r"[a-z0-9][a-z0-9_.-]{0,39}")
RESERVED = {"con", "prn", "aux", "nul", *(f"{prefix}{i}" for prefix in ("com", "lpt") for i in range(1, 10))}


def path(value):
    demand(isinstance(value, str) and 1 <= len(value) <= 160, "invalid_path")
    segments = value.split("/")
    demand(all(SEGMENT.fullmatch(segment) and not segment.endswith(".")
               and segment.split(".", 1)[0] not in RESERVED for segment in segments),
           "invalid_path", path=value)
    return value


def sha(value):
    demand(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value), "invalid_digest")
    return value


def bytes_of(value):
    demand(isinstance(value, str) and len(value) <= MAX_FILE_BYTES, "invalid_content")
    try:
        encoded = value.encode("utf-8")
    except UnicodeError:
        demand(False, "invalid_content_encoding")
    demand(len(encoded) <= MAX_FILE_BYTES, "content_too_large", limit=MAX_FILE_BYTES)
    return encoded


def describe(value):
    encoded = bytes_of(value)
    return {"sha": sha256(encoded).hexdigest(), "bytes": len(encoded)}


def sorted_tree(tree):
    return [{"path": p, **tree[p]} for p in sorted(tree)]


def valid_tree(paths):
    paths = set(paths)
    for file in sorted(paths):
        parts = file.split("/")
        demand(not any("/".join(parts[:i]) in paths for i in range(1, len(parts))),
               "file_directory_collision", path=file)


def manifest(raw, minimum=0):
    result = {}
    for entry in sequence(raw, MAX_FILES, minimum):
        fields(entry, "path", "sha", "bytes")
        name = path(entry["path"])
        demand(name not in result, "duplicate_file", path=name)
        result[name] = {"sha": sha(entry["sha"]), "bytes": number(entry["bytes"], maximum=MAX_FILE_BYTES)}
    valid_tree(result)
    return sorted_tree(result)


def describe_tree(files):
    return sorted_tree({name: describe(data) for name, data in files.items()})


def tree_bytes(entries):
    return sum(entry["bytes"] for entry in entries)


def fingerprint(entries):
    return digest(entries)


def differences(expected, observed):
    first = {entry["path"]: entry for entry in expected}
    second = {entry["path"]: entry for entry in observed}
    return {"missing": sorted(first.keys() - second.keys()), "extra": sorted(second.keys() - first.keys()),
            "changed": sorted(p for p in first.keys() & second.keys() if first[p] != second[p])}


def exact(expected, observed):
    return not any(differences(expected, observed).values())


def full_entries(raw):
    entries = []
    for entry in sequence(raw, MAX_FILES, 1):
        fields(entry, "path", "content")
        name = path(entry["path"])
        bytes_of(entry["content"])
        entries.append({"path": name, "content": entry["content"]})
    unique(entry["path"] for entry in entries)
    valid_tree(entry["path"] for entry in entries)
    return sorted(entries, key=lambda entry: entry["path"])


def delta_entries(raw):
    entries = []
    for entry in sequence(raw, 2 * MAX_FILES):
        fields(entry, "path", "before", "op", optional=("content",))
        name = path(entry["path"])
        before = entry["before"]
        if before is not None:
            sha(before)
        op = entry["op"]
        if op == "put":
            demand("content" in entry, "missing_put_content", path=name)
            bytes_of(entry["content"])
        else:
            demand(op == "delete" and before is not None and "content" not in entry,
                   "invalid_delta_operation", path=name)
        entries.append(dict(entry))
    unique(entry["path"] for entry in entries)
    return sorted(entries, key=lambda entry: entry["path"])


def apply_delta(base, entries):
    # All preconditions refer to the same original tree. Mutations are simultaneous.
    for entry in entries:
        name = entry["path"]
        prior = describe(base[name])["sha"] if name in base else None
        demand(prior == entry["before"], "delta_precondition_failed", path=name,
               expected=entry["before"], actual=prior)
    result = dict(base)
    for entry in entries:
        name = entry["path"]
        if entry["op"] == "delete":
            del result[name]
        else:
            result[name] = entry["content"]
    demand(len(result) <= MAX_FILES, "materialized_tree_too_large")
    valid_tree(result)
    return result
