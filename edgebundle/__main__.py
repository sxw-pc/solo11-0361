"""Local CLI for business commands, scripted demonstration, and replay."""
import argparse
from contextlib import closing
import json
import sqlite3
import sys

from .audit import audit
from .codec import Refusal
from .demo import demo
from .service import Service
from .store import connect, read_only, snapshot


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    actions = parser.add_subparsers(dest="mode", required=True)
    command = actions.add_parser("command")
    command.add_argument("action")
    command.add_argument("request_id")
    command.add_argument("json_input")
    actions.add_parser("demo")
    view = actions.add_parser("snapshot")
    view.add_argument("table")
    actions.add_parser("audit")
    args = parser.parse_args(argv)
    try:
        if args.mode in {"snapshot", "audit"}:
            with read_only(args.db) as db:
                if args.mode == "snapshot":
                    result, status = snapshot(db, args.table), 0
                else:
                    result = audit(db)
                    status = 0 if result["verified"] else 1
        else:
            with closing(connect(args.db)) as db:
                service = Service(db)
                if args.mode == "demo":
                    result, status = demo(service), 0
                else:
                    raw = sys.stdin.read() if args.json_input == "-" else args.json_input
                    result = service.command(args.action, args.request_id, json.loads(raw))
                    status = 0 if result["ok"] else 2
    except Refusal as error:
        result, status = error.result, 2
    except (OSError, ValueError, sqlite3.Error) as error:
        result, status = {"ok": False, "code": "local_error", "detail": str(error)}, 1
    print(json.dumps(result, sort_keys=True, ensure_ascii=True))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
