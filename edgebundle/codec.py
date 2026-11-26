"""Canonical command encoding and bounded business inputs."""
from hashlib import sha256
import json
import re


class Refusal(Exception):
    def __init__(self, code, **details):
        self.result = {"ok": False, "code": code, **details}
        super().__init__(code)


def demand(condition, code, **details):
    if not condition:
        raise Refusal(code, **details)


def accepted(code, **details):
    return {"ok": True, "code": code, **details}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def digest(value):
    return sha256(canonical(value).encode("ascii")).hexdigest()


def fields(value, *required, optional=()):
    demand(isinstance(value, dict), "expected_object")
    missing = sorted(set(required) - value.keys())
    extra = sorted(value.keys() - set(required) - set(optional))
    demand(not missing and not extra, "invalid_fields", missing=missing, extra=extra)
    return value


def key(value):
    demand(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value),
           "invalid_identifier")
    return value


def number(value, minimum=0, maximum=10**9):
    demand(type(value) is int and minimum <= value <= maximum,
           "invalid_integer", minimum=minimum, maximum=maximum)
    return value


def sequence(value, limit, minimum=0):
    demand(isinstance(value, list) and minimum <= len(value) <= limit,
           "invalid_list_size", minimum=minimum, maximum=limit)
    return value


def choice(value, *options):
    demand(value in options, "invalid_choice", options=list(options))
    return value


def unique(values):
    values = list(values)
    demand(len(values) == len(set(values)), "duplicate_member")
    return values


def row(db, sql, args, code, **details):
    result = db.execute(sql, args).fetchone()
    demand(result is not None, code, **details)
    return result


def absent(db, sql, args, code):
    demand(db.execute(sql, args).fetchone() is None, code)
