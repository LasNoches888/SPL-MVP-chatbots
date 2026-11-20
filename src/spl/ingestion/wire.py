import json
import re
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints

MAX_BYTES = 256 * 1024
MAX_INT = 2**53 - 1
Identifier = Annotated[str, StringConstraints(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$')]
Number = Annotated[int, Field(ge=1, le=MAX_INT)]
Digest = Annotated[str, StringConstraints(pattern=r'^[a-f0-9]{64}$')]


class Fault(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Fault(400, 'JSON_DUPLICATE_KEY')
        if key == 'payload_context':
            raise Fault(422, 'CONTEXT_UNSUPPORTED')
        result[key] = value
    return result


def validate_tree(value, depth=0):
    if depth > 16:
        raise Fault(400, 'JSON_DEPTH')
    if isinstance(value, dict):
        for item in value.values():
            validate_tree(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            validate_tree(item, depth + 1)
    elif type(value) is float or (type(value) is int and abs(value) > MAX_INT):
        raise Fault(400, 'JSON_NUMBER_UNSUPPORTED')


def decode(raw):
    if len(raw) > MAX_BYTES:
        raise Fault(413, 'MESSAGE_SIZE')
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=unique_pairs)
        validate_tree(value)
        canonical(value)
    except (ValueError, RecursionError):
        raise Fault(400, 'JSON_INVALID') from None
    if not isinstance(value, dict):
        raise Fault(422, 'OBJECT_REQUIRED')
    return value


def epoch(value):
    try:
        if not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)', value):
            raise ValueError
        return datetime.fromisoformat(value).timestamp()
    except (ValueError, OverflowError, OSError):
        raise Fault(422, 'TIME_INVALID') from None


def stamp(value):
    return datetime.fromtimestamp(value, UTC).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


class Scope(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    service_id: Identifier
    client_instance_id: Identifier
    profile_id: Identifier
    profile_version: Identifier
    policy_version: Identifier


class Envelope(Scope):
    schema_version: Literal['1.0']
    event_id: Identifier
    correlation_id: Identifier


class DecisionRequest(Envelope):
    message_type: Literal['DECISION_REQUEST']
    timestamp: str
    operation_id: Identifier
    operation_revision: Number
    operation_type: Literal['input', 'tool_call', 'tool_result', 'output']
    criticality: Literal['CRITICAL']
    parameters_digest: Digest
    attempt_id: Identifier
    deadline_at: str
    operation_expires_at: str
    event_type: Literal['input', 'tool_call', 'tool_result', 'output']
    phase: Literal['before']
    delivery_mode: Literal['sync']
    sensitivity: Identifier
    data_mode: Literal['MINIMIZED']
    payload_redacted: JsonValue
    metadata: dict
    review_id: Identifier | None = None
    snapshot_retained: Literal[True] | None = None


class Delivery(Envelope):
    message_type: Literal['ERROR', 'EVENT', 'HEARTBEAT']
    timestamp: str
    operation_id: Identifier | None = None
    operation_revision: Number | None = None
    error_code: Identifier | None = None
    retryable: bool | None = None
    event_type: Identifier | None = None
    data_mode: Literal['MINIMIZED'] = 'MINIMIZED'
    payload_redacted: dict
    metadata: dict


class Result(Envelope):
    message_type: Literal['DECISION_RESULT']
    decision_id: Identifier
    operation_id: Identifier
    operation_revision: Number
    enforcement_status: Literal['APPLIED', 'EXPIRED', 'BLOCKED', 'REJECTED', 'CANCELLED', 'NOT_APPLIED']
    execution_status: Literal['NOT_EXECUTED', 'SUCCEEDED', 'FAILED', 'UNKNOWN']
    applied_at: str
    reason_code: Identifier


class Ack(BaseModel):
    durable: Literal[True] = True
    event_id: Identifier
