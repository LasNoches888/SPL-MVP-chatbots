"""Proposed C/B wire contract. Only safe codes are used in exceptions."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

MAX_BYTES = 256 * 1024
MAX_DEPTH = 16


class SafetyError(Exception):
    """Never include payloads, URLs, keys or upstream exception text."""


class CoreRateLimited(SafetyError):
    """The HTTPS endpoint returned HTTP 429."""

    def __init__(self, message="CORE_RATE_LIMIT", *, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


def _check(value, depth=0):
    if depth > MAX_DEPTH:
        raise SafetyError("JSON_DEPTH")
    if isinstance(value, dict):
        if any(not isinstance(k, str) for k in value):
            raise SafetyError("JSON_KEY")
        for v in value.values():
            _check(v, depth + 1)
    elif isinstance(value, list):
        for v in value:
            _check(v, depth + 1)
    elif value is None or type(value) in (str, bool, int):
        if type(value) is int and abs(value) > 2**53 - 1:
            raise SafetyError("JSON_INTEGER")
    elif type(value) is float:
        # Excluded until A/B agree on a cross-language canonical number format.
        raise SafetyError("JSON_FLOAT_UNSUPPORTED")
    else:
        raise SafetyError("JSON_TYPE")


def canonical(value) -> bytes:
    _check(value)
    try:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (ValueError, UnicodeError, TypeError, RecursionError):
        raise SafetyError("JSON_ENCODING") from None
    if len(raw) > MAX_BYTES:
        raise SafetyError("MESSAGE_SIZE")
    return raw


def decode(raw: bytes):
    if len(raw) > MAX_BYTES:
        raise SafetyError("MESSAGE_SIZE")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise SafetyError("JSON_DUPLICATE_KEY")
            result[key] = value
        return result

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs)
        _check(value)
        return value
    except (ValueError, UnicodeError, TypeError, RecursionError):
        raise SafetyError("JSON_INVALID") from None


def stamp(epoch=None):
    return datetime.fromtimestamp(time.time() if epoch is None else epoch,
                                  timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def epoch(text):
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if value.utcoffset() is None:
            raise ValueError()
        result = value.timestamp()
        if not math.isfinite(result):
            raise ValueError()
        return result
    except (ValueError, TypeError, AttributeError, OverflowError):
        raise SafetyError("TIME_INVALID") from None


def digest(key: bytes, value) -> str:
    if len(key) < 32:
        raise SafetyError("KEY_TOO_SHORT")
    return hmac.new(key, canonical(value), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class Profile:
    service_id: str = "demo-service"
    client_instance_id: str = "demo-client"
    profile_id: str = "demo-profile"
    profile_version: str = "1"
    policy_version: str = "1"
    recipient: str = "test-recipient"
    tools: tuple[str, ...] = ("read_fixture", "send_test_message")
    secret_values: tuple[str, ...] = field(default=(), repr=False)
    forbidden_fields: tuple[str, ...] = ("password", "api_key", "authorization", "secret")
    attempt_seconds: int = 15
    operation_seconds: int = 900
    review_seconds: int = 900
    max_pending: int = 32
    max_buffer_bytes: int = 16384

    def __post_init__(self):
        if not (0 < self.attempt_seconds <= 15 and 0 < self.operation_seconds <= 900
                and 0 < self.review_seconds <= self.operation_seconds
                and self.max_pending > 0 and self.max_buffer_bytes > 0):
            raise SafetyError("PROFILE_LIMITS")
        if any(not s for s in self.secret_values):
            raise SafetyError("SECRET_CONFIG")

    def public_versions(self):
        return {k: getattr(self, k) for k in ("service_id", "client_instance_id", "profile_id",
                                            "profile_version", "policy_version")}


@dataclass(frozen=True)
class Operation:
    operation_id: str
    revision: int
    operation_type: str
    snapshot: bytes = field(repr=False)
    created_at: float
    expires_at: float
    monotonic_expires: float
    output_buffered: bool = False

    @classmethod
    def capture(cls, operation_type, parameters, profile, *, operation_id=None, revision=1):
        if operation_type not in ("input", "tool_call", "tool_result", "output"):
            raise SafetyError("OPERATION_TYPE")
        if type(revision) is not int or revision < 1:
            raise SafetyError("OPERATION_REVISION")
        now = time.time()
        return cls(operation_id or str(uuid.uuid4()), revision, operation_type,
                   canonical(parameters), now, now + profile.operation_seconds,
                   time.monotonic() + profile.operation_seconds)

    def parameters(self):
        return decode(self.snapshot)  # Fresh copy; caller mutation cannot alter snapshot.

    def signed_value(self):
        value = {"operation_type": self.operation_type, "parameters": self.parameters(),
                 "operation_id": self.operation_id, "operation_revision": self.revision}
        if self.output_buffered:
            value["output_buffer"] = "complete-v1"
        return value


def local_check(operation: Operation, profile: Profile):
    """Fail closed for known secrets and fields; no universal DLP claim."""
    value = operation.parameters()

    def visit(item):
        if isinstance(item, dict):
            for key, v in item.items():
                if key.lower() in profile.forbidden_fields:
                    raise SafetyError("LOCAL_FORBIDDEN_FIELD")
                visit(key)
                visit(v)
        elif isinstance(item, list):
            for v in item:
                visit(v)
        elif isinstance(item, str):
            if any(secret in item for secret in profile.secret_values):
                raise SafetyError("LOCAL_SECRET")

    visit(value)
    if len(operation.snapshot) > profile.max_buffer_bytes:
        raise SafetyError("LOCAL_BUFFER_LIMIT")
    if operation.output_buffered and (
        operation.operation_type != "output" or not isinstance(value, dict) or value.keys() != {"recipient", "text"}
        or value["recipient"] != profile.recipient or not isinstance(value["text"], str)
    ):
        raise SafetyError("LOCAL_DESTINATION_DENIED")
    if operation.operation_type == "tool_call":
        if not isinstance(value, dict) or set(value) != {"tool", "arguments"}:
            raise SafetyError("TOOL_SCHEMA")
        tool, args = value["tool"], value["arguments"]
        if tool not in profile.tools or not isinstance(args, dict):
            raise SafetyError("LOCAL_TOOL_DENIED")
        if tool == "send_test_message":
            if set(args) != {"recipient", "text"} or args["recipient"] != profile.recipient or not isinstance(args["text"], str):
                raise SafetyError("LOCAL_DESTINATION_DENIED")
        elif tool == "read_fixture":
            if set(args) != {"record_id"} or args["record_id"] not in ("record-1", "record-2"):
                raise SafetyError("LOCAL_RESOURCE_DENIED")
    # Declared MVP representation: intact approved text/JSON after known-secret exclusion.
    # General sensitive-entity redaction belongs to the full product, not this demo.
    return value
