"""Reference math for the A-M01 proposal. Safe for offline contract fixtures."""

from dataclasses import dataclass
from enum import StrEnum

from detection.signals import is_rank


class OperationType(StrEnum):
    INPUT = "input"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    OUTPUT = "output"


TEXT_OPERATIONS = (OperationType.INPUT, OperationType.TOOL_RESULT)


class Action(StrEnum):
    ALLOW = "ALLOW"
    REVIEW = "REVIEW"
    BLOCK = "BLOCK"


@dataclass(frozen=True)
class CandidateThresholds:
    review_at: int
    block_at: int
    qwen_from: int
    qwen_through: int

    def __post_init__(self) -> None:
        if not all(map(is_rank, (self.review_at, self.block_at, self.qwen_from, self.qwen_through))):
            raise ValueError("INVALID_PROFILE_THRESHOLDS")
        if not 0 < self.review_at < self.block_at or self.qwen_from > self.qwen_through:
            raise ValueError("INVALID_PROFILE_THRESHOLDS")


def requires_qwen(
    operation: OperationType,
    d1_rank: int,
    *,
    rule_ambiguity: bool,
    thresholds: CandidateThresholds,
) -> bool:
    """Use only after precheck and a successful required D1 check."""
    if not isinstance(operation, OperationType) or not is_rank(d1_rank) or type(rule_ambiguity) is not bool:
        raise ValueError("INVALID_ROUTING_INPUT")
    return operation in TEXT_OPERATIONS and (
        rule_ambiguity or thresholds.qwen_from <= d1_rank <= thresholds.qwen_through
    )


def risk_rank(
    operation: OperationType, *, d1_rank: int | None, qwen_rank: int | None, qwen_required: bool
) -> int:
    """Apply only after validating the plan and successful mandatory signals."""
    if not isinstance(operation, OperationType) or type(qwen_required) is not bool:
        raise ValueError("INVALID_RISK_INPUT")
    if qwen_required and qwen_rank is None:
        raise ValueError("REQUIRED_QWEN_RANK_MISSING")
    if operation in TEXT_OPERATIONS:
        if not is_rank(d1_rank) or (qwen_rank is not None and not is_rank(qwen_rank)):
            raise ValueError("INVALID_RANK")
        return max(d1_rank, qwen_rank) if qwen_rank is not None else d1_rank
    if operation in (OperationType.TOOL_CALL, OperationType.OUTPUT) and d1_rank is None and qwen_rank is None:
        return 0
    raise ValueError("INVALID_RISK_INPUT")


def classify_risk(rank: int, thresholds: CandidateThresholds, *, review_allowed: bool) -> Action:
    """Classify an already validated rank. K5 prechecks and failure gates come first."""
    if not is_rank(rank) or type(review_allowed) is not bool:
        raise ValueError("INVALID_RISK_INPUT")
    if rank >= thresholds.block_at:
        return Action.BLOCK
    if rank >= thresholds.review_at:
        return Action.REVIEW if review_allowed else Action.BLOCK
    return Action.ALLOW
