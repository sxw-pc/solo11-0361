"""Independent transport medium between the control machine and the site.

The carrier is a directory that neither ledger owns.  A sender writes a message
file and then exits; the bytes remain readable by a third party and can be
delivered to the receiver later, unchanged.  Delivery is a file move/import the
receiver performs through its own command interface, so a send succeeding or an
application answering is never treated as a cutover receipt.
"""
import json
import re
from pathlib import Path

from .codec import canonical, demand, digest

_NAME = re.compile(r"[A-Za-z0-9_.-]{1,96}")


def carrier_dir(path):
    directory = Path(path)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "outbox").mkdir(exist_ok=True)
    (directory / "delivered").mkdir(exist_ok=True)
    return directory


def _message_name(message):
    return message["message_id"] + ".json"


def dispatch(directory, message):
    # The write is complete and independent of the sending process once this returns.
    demand(isinstance(message, dict) and {"message_id", "type", "payload", "digest"} <= set(message),
           "malformed_message")
    target = carrier_dir(directory) / "outbox"
    name = _message_name(message)
    demand(_NAME.fullmatch(name), "invalid_message_name")
    path = target / name
    if path.exists():
        stored = json.loads(path.read_text(encoding="utf-8"))
        demand(canonical(stored) == canonical(message), "carrier_message_conflict")
    else:
        path.write_text(json.dumps(message, sort_keys=True, ensure_ascii=True), encoding="utf-8")
    return {"path": str(path), "message_id": message["message_id"], "digest": message["digest"]}


def pending(directory):
    outbox = carrier_dir(directory) / "outbox"
    return sorted(item.name for item in outbox.glob("*.json"))


def read_message(directory, name):
    demand(_NAME.fullmatch(name), "invalid_message_name")
    outbox = carrier_dir(directory) / "outbox"
    path = outbox / name
    demand(path.exists(), "carrier_message_missing", name=name)
    return json.loads(path.read_text(encoding="utf-8"))


def deliver(directory, name):
    # Hand the still-immutable bytes to the receiver; keep a copy under delivered/ so the
    # transfer remains auditable even after the original outbox entry is consumed.
    outbox = carrier_dir(directory) / "outbox"
    delivered = carrier_dir(directory) / "delivered"
    path = outbox / name
    demand(path.exists(), "carrier_message_missing", name=name)
    message = json.loads(path.read_text(encoding="utf-8"))
    (delivered / name).write_text(json.dumps(message, sort_keys=True, ensure_ascii=True), encoding="utf-8")
    path.unlink()
    return message


def verify_detached(directory, message):
    # A third party can confirm the bytes left the sender before any receiver is reachable.
    name = _message_name(message)
    path = carrier_dir(directory) / "outbox" / name
    demand(path.exists(), "message_not_detached", name=name)
    stored = json.loads(path.read_text(encoding="utf-8"))
    demand(canonical(stored) == canonical(message), "detached_bytes_changed")
    demand(stored["digest"] == digest({"type": stored["type"], "payload": stored["payload"]}),
           "detached_digest_bad")
    return {"detached": True, "path": str(path), "message_id": message["message_id"],
            "digest": message["digest"]}
