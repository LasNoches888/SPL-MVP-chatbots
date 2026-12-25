"""Proposed internal A/B contract. B owns request normalization and persistence."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from detection.ports import AllowedEvaluationView, AttemptBudget
from detection.signals import CheckSpec, DetectorId, DetectorSignal
from policy.candidate import Action, CandidateThresholds, OperationType


class Readiness(StrEnum):
    OK = "OK"
    DEGRADED = "DEGRADED"
    UNAVAILABLE = "UNAVAILABLE"


class ReasonCode(StrEnum):
    DETECTOR_UNAVAILABLE = "DETECTOR_UNAVAILABLE"
    INVALID_PROFILE = "INVALID_PROFILE"
    RIGHTS_DENIED = "RIGHTS_DENIED"
    TOOL_DENIED = "TOOL_DENIED"
    PARAMETERS_DENIED = "PARAMETERS_DENIED"
    DESTINATION_DENIED = "DESTINATION_DENIED"
    LOCAL_SECRET = "LOCAL_SECRET"
    LOCAL_CHECK_REQUIRED = "LOCAL_CHECK_REQUIRED"
    OUTPUT_BUFFER_REQUIRED = "OUTPUT_BUFFER_REQUIRED"
    DEADLINE_EXCEEDED = "DEADLINE_EXCEEDED"
    EVALUATION_MISMATCH = "EVALUATION_MISMATCH"
    REQUIRED_CHECK_FAILED = "REQUIRED_CHECK_FAILED"
    DETECTOR_TIMEOUT = "DETECTOR_TIMEOUT"
    INSUFFICIENT_REQUIRED_DATA = "INSUFFICIENT_REQUIRED_DATA"
    INPUT_RISK_REQUIRES_REVIEW = "INPUT_RISK_REQUIRES_REVIEW"
    RISK_THRESHOLD_EXCEEDED = "RISK_THRESHOLD_EXCEEDED"
    REVIEW_NOT_PERMITTED = "REVIEW_NOT_PERMITTED"
    PROFILE_CHANGED = "PROFILE_CHANGED"
    SNAPSHOT_MISSING = "SNAPSHOT_MISSING"
    REVIEW_INVALID = "REVIEW_INVALID"
    REVIEW_APPROVED = "REVIEW_APPROVED"
    CHECKS_PASSED = "CHECKS_PASSED"


@dataclass(frozen=True)
class DetectorHealth:
    detector_id: DetectorId
    verified_version: str | None
    ready: bool


@dataclass(frozen=True)
class Health:
    status: Readiness
    reasons: tuple[ReasonCode, ...] = ()
    detectors: tuple[DetectorHealth, ...] = ()


@dataclass(frozen=True)
class TrustedProfile:
    """A-facing portion of the approved K3 profile; rules_ref is pinned by version."""

    service_id: str
    profile_id: str
    profile_version: str
    policy_version: str
    rules_ref: str
    d1_version: str
    qwen_version: str
    thresholds: CandidateThresholds
    manual_review_reason_codes: frozenset[ReasonCode]
    review_assignment_ref: str | None
    optional_qwen_ms: int | None = None
    signal_ttl_seconds: tuple[tuple[DetectorId, int], ...] = ()

    def __post_init__(self) -> None:
        optional = self.optional_qwen_ms
        if optional is not None and (type(optional) is not int or optional <= 0):
            raise ValueError("INVALID_OPTIONAL_BUDGET")
        if any(not isinstance(detector, DetectorId) or type(ttl) is not int or ttl <= 0
               for detector, ttl in self.signal_ttl_seconds):
            raise ValueError("INVALID_SIGNAL_TTL")
        if len(dict(self.signal_ttl_seconds)) != len(self.signal_ttl_seconds):
            raise ValueError("DUPLICATE_SIGNAL_TTL")


@dataclass(frozen=True)
class Attempt:
    service_id: str
    client_instance_id: str
    operation_id: str
    operation_revision: int
    operation_type: OperationType
    parameters_digest: str
    attempt_id: str
    accepted_at: datetime
    deadline_at: datetime
    operation_expires_at: datetime
    critical: bool
    task_contract_id: str | None = None
    task_contract_expires_at: datetime | None = None
    review_id: str | None = None

    def snapshot_binding(self) -> tuple:
        return (
            self.service_id, self.client_instance_id, self.operation_id, self.operation_revision,
            self.operation_type, self.parameters_digest, self.operation_expires_at, self.critical,
            self.task_contract_id, self.task_contract_expires_at,
        )


@dataclass(frozen=True)
class OperationFacts:
    """Verified facts supplied by K1–K3 for the request and approved C2 path."""

    rights_granted: bool
    local_checks_passed: bool
    output_buffer_complete: bool = False
    output_destination: str | None = None
    rule_ambiguity: bool = False


@dataclass(frozen=True)
class EvaluationContext:
    attempt: Attempt
    profile: TrustedProfile
    budget: AttemptBudget
    normalized_parameters: bytes = field(repr=False)
    facts: OperationFacts | None = None
    evidence_by_fragment: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class PrecheckResult:
    """Any denial is terminal. Ambiguity is derived by trusted rules."""

    attempt: Attempt
    profile: TrustedProfile
    denials: tuple[ReasonCode, ...] = ()
    rule_ambiguity: bool = False
    review_required: bool = False


@dataclass(frozen=True)
class Evaluation:
    precheck: PrecheckResult
    plan: tuple[CheckSpec, ...]
    signals: tuple[DetectorSignal, ...]
    status: Readiness
    # Diagnostics for this attempt only. Timing never participates in approval.
    qwen_inference_ms: int | None = field(default=None, compare=False)


@dataclass(frozen=True)
class DecisionDraft:
    action: Action
    risk_score: int
    reasons: tuple[ReasonCode, ...]
    detector_signals: tuple[DetectorSignal, ...]


@dataclass(frozen=True)
class ReviewBinding:
    """Verified facts from B, linked to the original evaluation and operator command."""

    review_id: str
    original_attempt: Attempt
    original_profile: TrustedProfile
    review_expires_at: datetime
    approved_actor_id: str
    snapshot_retained: bool
    state: str
    opened_at: datetime
    approved_at: datetime
    actor_still_authorized: bool
    original_draft: DecisionDraft


class K4(Protocol):
    def evaluate(
        self, context: EvaluationContext, view: AllowedEvaluationView, precheck: PrecheckResult
    ) -> Evaluation:
        """Use the common deadline and return only validated, scoped signals."""
        ...


class K5(Protocol):
    def precheck(self, context: EvaluationContext) -> PrecheckResult: ...

    def decide(
        self, context: EvaluationContext, precheck: PrecheckResult, evaluation: Evaluation | None
    ) -> DecisionDraft: ...

    def revalidate(
        self, context: EvaluationContext, view: AllowedEvaluationView, review: ReviewBinding,
        previous_evaluation: Evaluation,
    ) -> DecisionDraft:
        """Repeat hard checks and validate approval, binding, freshness and required checks."""
        ...


class RoleAPort(K4, K5, Protocol):
    def ready(self, profile: TrustedProfile) -> Health:
        """Check configuration and required artifacts without heavy inference."""
        ...
