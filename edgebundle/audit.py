"""Replay the journal into empty SQLite and compare decisions and projections."""
from contextlib import closing
import json
import sqlite3

from .codec import Refusal, canonical
from .service import Service
from .store import GENESIS, connect, input_hash, snapshot


def tables(db):
    return {name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")
            if not name.startswith("sqlite_")}


def replay(source, service, differences):
    journal = snapshot(source, "command_journal")
    previous = GENESIS
    for index, entry in enumerate(journal, 1):
        seq, request = entry["seq"], entry["request_id"]
        action, raw = entry["action"], entry["payload"]
        if seq != index:
            differences.append({"kind": "journal_gap", "expected": index, "stored": seq})
        calculated = input_hash(seq, request, action, raw, previous)
        if entry["prev_hash"] != previous or entry["entry_hash"] != calculated:
            differences.append({"kind": "input_chain", "request_id": request})
        previous = entry["entry_hash"]
        try:
            payload = json.loads(raw)
            outcome = service.command(action, request, payload)
            if canonical(outcome) != entry["outcome"]:
                differences.append({"kind": "archived_decision", "request_id": request})
        except (Refusal, ValueError, TypeError, sqlite3.Error) as error:
            differences.append({"kind": "replay_error", "request_id": request, "error": str(error)})
    return len(journal)


def compare(source, rebuilt, differences):
    actual, expected = tables(source), tables(rebuilt)
    # Tables added after a ledger was created are absent from old on-disk ledgers but present in
    # an empty rebuilt database.  Their absence is an upgrade gap, not audit drift; genuine
    # projections common to both ledgers are still compared row for row.
    added_later = expected - actual
    for table in sorted(actual - expected):
        differences.append({"kind": "projection_presence", "table": table})
    for table in sorted(actual & expected):
        observed, regenerated = snapshot(source, table), snapshot(rebuilt, table)
        if observed != regenerated:
            first = next((i for i, (a, b) in enumerate(zip(observed, regenerated)) if a != b),
                         min(len(observed), len(regenerated)))
            differences.append({"kind": "projection", "table": table, "first_different_row": first,
                                "stored_rows": len(observed), "rebuilt_rows": len(regenerated)})
    return sorted((expected - {"command_journal", "journal_head"}) - added_later)


def audit(source):
    differences = []
    with closing(connect(":memory:")) as rebuilt:
        service = Service(rebuilt)
        try:
            count = replay(source, service, differences)
            projections = compare(source, rebuilt, differences)
        except (Refusal, TypeError, ValueError, sqlite3.Error) as error:
            differences.append({"kind": "unreadable_ledger", "error": str(error)})
            count, projections = 0, []
    return {"verified": not differences, "commands": count,
            "business_projections": projections, "differences": differences}
