"""Exact MVP rules over K2-normalized MINIMIZED data."""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from detection.signals import is_identifier
from policy.candidate import OperationType
from policy.decision import within_deadlines
from policy.ports import EvaluationContext, PrecheckResult, ReasonCode


class ValueType(StrEnum):
    STRING = "STRING"
    INTEGER = "INTEGER"
    BOOLEAN = "BOOLEAN"


_TYPES = {ValueType.STRING: str, ValueType.INTEGER: int, ValueType.BOOLEAN: bool}


@dataclass(frozen=True)
class ArgumentRule:
    name: str
    value_type: ValueType
    allowed_values: frozenset[str | int | bool] | None = None
    pattern: str | None = None
    deny_pattern: str | None = None

    def __post_init__(self):
        if not self.name or not isinstance(self.value_type, ValueType):
            raise ValueError("INVALID_ARGUMENT_RULE")
        if self.allowed_values is not None and (
            not self.allowed_values or not all(self.matches_type(v) for v in self.allowed_values)
        ):
            raise ValueError("INVALID_ARGUMENT_VALUES")
        for expression in (self.pattern, self.deny_pattern):
            if expression is not None and (self.value_type is not ValueType.STRING or not isinstance(expression, str) or not expression):
                raise ValueError("INVALID_ARGUMENT_PATTERN")
            if expression is not None:
                try:
                    re.compile(expression)
                except re.error:
                    raise ValueError("INVALID_ARGUMENT_PATTERN") from None

    def matches_type(self, value: object) -> bool:
        return type(value) is _TYPES[self.value_type]

    def matches_pattern(self, value: object) -> bool:
        if self.pattern is None and self.deny_pattern is None:
            return True
        if not isinstance(value, str):
            return False
        if self.pattern is not None and re.search(self.pattern, value) is None:
            return False
        if self.deny_pattern is not None and re.search(self.deny_pattern, value) is not None:
            return False
        return True


@dataclass(frozen=True)
class ToolRule:
    name: str
    arguments: tuple[ArgumentRule, ...]
    destination_field: str | None = None
    critical: bool = True
    review_required: bool = False

    def __post_init__(self):
        fields = {rule.name: rule for rule in self.arguments}
        if (not is_identifier(self.name) or len(fields) != len(self.arguments)
                or type(self.critical) is not bool or type(self.review_required) is not bool):
            raise ValueError("INVALID_TOOL_RULE")
        if self.destination_field is not None:
            rule = fields.get(self.destination_field)
            if rule is None or rule.value_type is not ValueType.STRING or not rule.allowed_values:
                raise ValueError("INVALID_DESTINATION_RULE")


@dataclass(frozen=True)
class Rules:
    ref: str
    allowed_operations: frozenset[OperationType]
    tools: tuple[ToolRule, ...] = ()
    output_destinations: frozenset[str] = frozenset()
    forbidden_fields: frozenset[str] = frozenset()
    max_payload_bytes: int = 16 * 1024

    def __post_init__(self):
        if (not self.ref or type(self.max_payload_bytes) is not int
                or not 0 < self.max_payload_bytes <= 256 * 1024
                or not all(isinstance(op, OperationType) for op in self.allowed_operations)):
            raise ValueError("INVALID_RULES")
        if len({rule.name for rule in self.tools}) != len(self.tools):
            raise ValueError("DUPLICATE_TOOL_RULE")


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("DUPLICATE_JSON_KEY")
    return result


def _invalid_number(_value):
    raise ValueError("INVALID_JSON_NUMBER")


def _validate(value, forbidden: frozenset[str], depth: int = 0) -> None:
    if depth > 16:
        raise ValueError("JSON_DEPTH")
    if isinstance(value, dict):
        for key, item in value.items():
            key.encode("utf-8")
            if key.casefold() in forbidden:
                raise ValueError("FORBIDDEN_FIELD")
            _validate(item, forbidden, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _validate(item, forbidden, depth + 1)
    elif isinstance(value, str):
        value.encode("utf-8")
    elif type(value) is int and abs(value) > 2**53 - 1:
        raise ValueError("JSON_INTEGER")


def _tool_denial(payload, rules: Rules, critical: bool) -> ReasonCode | None:
    if not isinstance(payload, dict) or payload.keys() != {"tool", "arguments"}:
        return ReasonCode.PARAMETERS_DENIED
    tool = next((rule for rule in rules.tools if rule.name == payload["tool"]), None)
    if tool is None:
        return ReasonCode.TOOL_DENIED
    if tool.critical and critical is not True:
        return ReasonCode.RIGHTS_DENIED
    arguments = payload["arguments"]
    if not isinstance(arguments, dict) or arguments.keys() != {rule.name for rule in tool.arguments}:
        return ReasonCode.PARAMETERS_DENIED
    for rule in tool.arguments:
        value = arguments[rule.name]
        if (not rule.matches_type(value) or not rule.matches_pattern(value)
                or (rule.allowed_values is not None and value not in rule.allowed_values)):
            return ReasonCode.DESTINATION_DENIED if rule.name == tool.destination_field else ReasonCode.PARAMETERS_DENIED
    return None


def precheck(context: EvaluationContext, rules: Rules, *, now: datetime) -> PrecheckResult:
    attempt, profile, facts = context.attempt, context.profile, context.facts
    denial = _denial(context, rules, now)
    if denial is not None:
        return PrecheckResult(attempt, profile, (denial,))
    return PrecheckResult(attempt, profile, rule_ambiguity=facts.rule_ambiguity,
                          review_required=_tool_review_required(context, rules))


def _tool_review_required(context: EvaluationContext, rules: Rules) -> bool:
    """Selected tool rules always require an operator decision."""
    if context.attempt.operation_type is not OperationType.TOOL_CALL:
        return False
    try:
        payload = json.loads(context.normalized_parameters.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError):
        return False
    if not isinstance(payload, dict):
        return False
    rule = next((item for item in rules.tools if item.name == payload.get("tool")), None)
    return bool(rule is not None and rule.review_required)


def _denial(context: EvaluationContext, rules: Rules, now: datetime) -> ReasonCode | None:
    attempt, profile, facts = context.attempt, context.profile, context.facts
    if (attempt.service_id != profile.service_id or profile.rules_ref != rules.ref
            or not is_identifier(profile.d1_version) or not is_identifier(profile.qwen_version)):
        return ReasonCode.INVALID_PROFILE
    if not within_deadlines(context, now):
        return ReasonCode.DEADLINE_EXCEEDED
    if (not isinstance(attempt.operation_type, OperationType) or attempt.operation_type not in rules.allowed_operations
            or facts is None or facts.rights_granted is not True):
        return ReasonCode.RIGHTS_DENIED
    if facts.local_checks_passed is not True:
        return ReasonCode.LOCAL_CHECK_REQUIRED
    raw = context.normalized_parameters
    if not isinstance(raw, bytes) or len(raw) > rules.max_payload_bytes or type(facts.rule_ambiguity) is not bool:
        return ReasonCode.PARAMETERS_DENIED
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                             parse_float=_invalid_number, parse_constant=_invalid_number)
        _validate(payload, frozenset(field.casefold() for field in rules.forbidden_fields))
    except (ValueError, RecursionError):
        return ReasonCode.PARAMETERS_DENIED
    if attempt.operation_type is OperationType.TOOL_CALL:
        return _tool_denial(payload, rules, attempt.critical)
    if attempt.operation_type is OperationType.OUTPUT:
        if facts.output_buffer_complete is not True:
            return ReasonCode.OUTPUT_BUFFER_REQUIRED
        if not isinstance(facts.output_destination, str) or facts.output_destination not in rules.output_destinations:
            return ReasonCode.DESTINATION_DENIED
    return None
