"""Local CLI for business commands, scripted demonstration, and replay."""
import argparse
from contextlib import closing
import json
import sqlite3
import sys

from .audit import audit
from . import carrier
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
    carrier_group = actions.add_parser("carrier")
    carrier_group.add_argument("carrier_action", choices=("dispatch", "pending", "read", "deliver", "verify"))
    carrier_group.add_argument("carrier_dir")
    carrier_group.add_argument("message", nargs="?", default="-")
    args = parser.parse_args(argv)
    try:
        if args.mode == "carrier":
            if args.carrier_action == "dispatch":
                raw = sys.stdin.read() if args.message == "-" else args.message
                result, status = {"ok": True, **carrier.dispatch(args.carrier_dir, json.loads(raw))}, 0
            elif args.carrier_action == "pending":
                result, status = {"ok": True, "pending": carrier.pending(args.carrier_dir)}, 0
            elif args.carrier_action == "read":
                result, status = {"ok": True, "message": carrier.read_message(
                    args.carrier_dir, args.message)}, 0
            elif args.carrier_action == "deliver":
                result, status = {"ok": True, "message": carrier.deliver(
                    args.carrier_dir, args.message)}, 0
            else:
                raw = sys.stdin.read() if args.message == "-" else args.message
                result, status = {"ok": True, **carrier.verify_detached(
                    args.carrier_dir, json.loads(raw))}, 0
        elif args.mode in {"snapshot", "audit"}:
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
