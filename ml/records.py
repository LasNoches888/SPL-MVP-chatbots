"""Strict JSON file input and stable byte representation for offline artifacts."""

import hashlib
import json
import math
from pathlib import Path


class InputError(ValueError):
    """A safe validation failure that can be printed by offline commands."""


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InputError("duplicate JSON object key")
    return result


def _invalid_number(_value):
    raise InputError("invalid JSON number")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise InputError("invalid JSON number")
    return number


def decode(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys,
                          parse_constant=_invalid_number, parse_float=_finite_float)
    except (ValueError, RecursionError) as exc:
        if isinstance(exc, InputError):
            raise
        raise InputError("invalid UTF-8 JSON") from None


def read_json(path: Path):
    return decode(path.read_bytes())


def read_jsonl(path: Path):
    with path.open("rb") as source:
        for number, line in enumerate(source, 1):
            if line.strip():
                try:
                    yield decode(line)
                except InputError:
                    raise InputError(f"invalid JSONL record on line {number}") from None


def encode(value) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        raise InputError("value cannot be serialized as UTF-8 JSON") from None


def sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def write_json(path: Path, value) -> None:
    with path.open("xb") as destination:
        destination.write(encode(value) + b"\n")
