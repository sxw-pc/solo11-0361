"""Atomic commands and an append-only input/output journal."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3

from .codec import Refusal, accepted, canonical, demand, digest, key


GENESIS = "0" * 64
JOURNAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS command_journal (
    seq INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    action TEXT NOT NULL,
    payload TEXT NOT NULL,
    outcome TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS journal_head (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    seq INTEGER NOT NULL,
    entry_hash TEXT NOT NULL
);
"""


def connect(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def initialize(db):
    ddl = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    try:
        db.executescript("BEGIN IMMEDIATE;\n" + JOURNAL_SCHEMA + ddl)
        db.execute("INSERT OR IGNORE INTO journal_head VALUES (1, 0, ?)", (GENESIS,))
        db.commit()
    except BaseException:
        db.rollback()
        raise


@contextmanager
def read_only(path):
    uri = Path(path).resolve(strict=True).as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only = ON")
        db.execute("BEGIN")
        yield db
    finally:
        db.close()


def input_hash(seq, request_id, action, payload, prev_hash):
    return digest([seq, request_id, action, payload, prev_hash])


def execute(db, handlers, action, request_id, payload):
    key(request_id)
    key(action)
    serialized = canonical(payload)
    db.execute("BEGIN IMMEDIATE")
    try:
        previous = db.execute(
            "SELECT action, payload, outcome FROM command_journal WHERE request_id = ?", (request_id,)
        ).fetchone()
        if previous:
            demand((previous["action"], previous["payload"]) == (action, serialized), "request_id_conflict")
            db.commit()
            return json.loads(previous["outcome"])
        head = db.execute("SELECT seq, entry_hash FROM journal_head WHERE id = 1").fetchone()
        tail = db.execute("SELECT seq, entry_hash FROM command_journal ORDER BY seq DESC LIMIT 1").fetchone()
        expected = tuple(tail) if tail else (0, GENESIS)
        demand(head is not None and tuple(head) == expected, "journal_head_mismatch")
        db.execute("SAVEPOINT business")
        try:
            handler = handlers.get(action)
            demand(handler is not None, "unknown_action", action=action)
            outcome = handler(db, payload)
        except Refusal as failure:
            db.execute("ROLLBACK TO business")
            outcome = failure.result
        db.execute("RELEASE business")
        seq, prev_hash = head["seq"] + 1, head["entry_hash"]
        entry_hash = input_hash(seq, request_id, action, serialized, prev_hash)
        db.execute("INSERT INTO command_journal VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (seq, request_id, action, serialized, canonical(outcome), prev_hash, entry_hash))
        db.execute("UPDATE journal_head SET seq = ?, entry_hash = ? WHERE id = 1", (seq, entry_hash))
        db.commit()
        return outcome
    except BaseException:
        db.rollback()
        raise


def snapshot(db, table):
    demand(isinstance(table, str) and not table.startswith("sqlite_"), "unknown_projection")
    spec = db.execute("SELECT name FROM sqlite_schema WHERE type = 'table' AND name = ?", (table,)).fetchone()
    demand(spec is not None, "unknown_projection", table=table)
    quoted = '"' + table.replace('"', '""') + '"'
    columns = db.execute(f"PRAGMA table_info({quoted})").fetchall()
    primary = [column["cid"] + 1 for column in sorted(columns, key=lambda c: c["pk"]) if column["pk"]]
    order = ",".join(str(i) for i in primary or range(1, len(columns) + 1))
    return [dict(item) for item in db.execute(f"SELECT * FROM {quoted} ORDER BY {order}")]
