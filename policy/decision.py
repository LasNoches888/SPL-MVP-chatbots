"""Model-independent reference decision for a new attempt under the A-M01 proposal."""

from datetime import datetime, timedelta

from detection.signals import (
    Assessment, Category, CheckFailure, CheckSpec, DetectorId, DetectorSignal, FailureCode, FindingCode, is_identifier,
)
from policy.candidate import Action, TEXT_OPERATIONS, OperationType, classify_risk, requires_qwen, risk_rank
from policy.ports import (
    Attempt, DecisionDraft, Evaluation, EvaluationContext, PrecheckResult, Readiness, ReasonCode,
)


UNSCORED_BLOCK_RANK = 100
QWEN_ON_UNSEEN_TEXT_POLICY = "d1-qwen-unseen-v1"
QWEN_ON_SECRET_POLICY = "d1-qwen-secret-v1"


def _secret_candidate(precheck: PrecheckResult, d1: Assessment | None) -> bool:
    """Only an isolated SECRET finding can enter the second-opinion route."""
    return (
        precheck.profile.policy_version == QWEN_ON_SECRET_POLICY
        and precheck.attempt.operation_type in TEXT_OPERATIONS
        and not precheck.rule_ambiguity
        and isinstance(d1, Assessment)
        and d1.score >= precheck.profile.thresholds.block_at
        and d1.categories == (Category.SECRET_DISCLOSURE_REQUEST,)
        and d1.reason_codes == (FindingCode.SECRET_DISCLOSURE_REQUEST,)
    )

_FAILURE_REASONS = {
    FailureCode.DETECTOR_TIMEOUT: ReasonCode.DETECTOR_TIMEOUT,
    FailureCode.INSUFFICIENT_DATA: ReasonCode.INSUFFICIENT_REQUIRED_DATA,
    FailureCode.D1_NO_KNOWN_FEATURES: ReasonCode.INSUFFICIENT_REQUIRED_DATA,
    FailureCode.DETECTOR_UNAVAILABLE: ReasonCode.DETECTOR_UNAVAILABLE,
}


def plan_candidate_checks(
    precheck: PrecheckResult, *, d1: Assessment | CheckFailure | None = None,
) -> tuple[CheckSpec, ...]:
    """Recompute the trusted text route after D1 reports its result."""
    operation = precheck.attempt.operation_type
    profile = precheck.profile
    if precheck.denials or operation not in TEXT_OPERATIONS:
        return ()
    first = CheckSpec(DetectorId.D1, profile.d1_version, required=True)
    if isinstance(d1, CheckFailure):
        if (profile.policy_version in (QWEN_ON_UNSEEN_TEXT_POLICY, QWEN_ON_SECRET_POLICY)
                and d1.reason_code is FailureCode.D1_NO_KNOWN_FEATURES):
            return (CheckSpec(DetectorId.D1, profile.d1_version, required=False),
                    CheckSpec(DetectorId.QWEN_4B, profile.qwen_version, required=True))
        return (first,)
    if d1 is not None and (_secret_candidate(precheck, d1) or requires_qwen(
        operation, d1.score, rule_ambiguity=precheck.rule_ambiguity, thresholds=profile.thresholds
    )):
        return first, CheckSpec(DetectorId.QWEN_4B, profile.qwen_version, required=True)
    if d1 is not None and profile.optional_qwen_ms is not None:
        return first, CheckSpec(DetectorId.QWEN_4B, profile.qwen_version, required=False)
    return (first,)


def attempt_ends(attempt: Attempt) -> tuple[datetime, ...]:
    ends = (attempt.deadline_at, attempt.operation_expires_at)
    if attempt.task_contract_expires_at is not None:
        ends += (attempt.task_contract_expires_at,)
    return ends


def within_deadlines(context: EvaluationContext, now: datetime) -> bool:
    attempt = context.attempt
    ends = attempt_ends(attempt)
    return (
        (attempt.task_contract_id is None) == (attempt.task_contract_expires_at is None)
        and all(value.utcoffset() == timedelta(0) for value in (now, attempt.accepted_at, *ends))
        and attempt.deadline_at - attempt.accepted_at <= timedelta(seconds=15)
        and attempt.accepted_at <= now < min(ends)
        and context.budget.seconds_remaining() > 0
    )


def _validated_signals(
    evaluation: Evaluation, attempt: Attempt, now: datetime, reusable: tuple[DetectorSignal, ...]
) -> dict[DetectorId, DetectorSignal] | None:
    signals = {signal.detector_id: signal for signal in evaluation.signals}
    d1_signal = signals.get(DetectorId.D1)
    d1 = d1_signal.result if d1_signal is not None else None
    expected = plan_candidate_checks(evaluation.precheck, d1=d1)
    if evaluation.plan != expected or len(signals) != len(evaluation.signals):
        return None

    expected_by_id = {check.detector_id: check for check in expected}
    for detector_id, signal in signals.items():
        check = expected_by_id.get(detector_id)
        if (
            check is None
            or signal.detector_version != check.detector_version
            or signal.required != check.required
            or signal.evaluated_at > now
            or (signal.evaluated_at < attempt.accepted_at and signal not in reusable)
        ):
            return None
    return signals


def _blocked(reason: ReasonCode, signals: tuple[DetectorSignal, ...] = ()) -> DecisionDraft:
    return DecisionDraft(Action.BLOCK, UNSCORED_BLOCK_RANK, (reason,), signals)


def decide_candidate(
    context: EvaluationContext,
    precheck: PrecheckResult,
    evaluation: Evaluation | None,
    *,
    now: datetime,
) -> DecisionDraft:
    """Reduce fresh, scoped checks to a draft for B."""
    return _decide(context, precheck, evaluation, now=now)


def _decide(
    context: EvaluationContext,
    precheck: PrecheckResult,
    evaluation: Evaluation | None,
    *,
    now: datetime,
    reusable: tuple[DetectorSignal, ...] = (),
) -> DecisionDraft:
    profile = context.profile
    attempt = context.attempt
    if (
        profile.service_id != attempt.service_id
        or not is_identifier(profile.d1_version)
        or not is_identifier(profile.qwen_version)
    ):
        return _blocked(ReasonCode.INVALID_PROFILE)
    if precheck.profile != profile:
        return _blocked(ReasonCode.PROFILE_CHANGED)
    if (
        precheck.attempt != attempt
        or not isinstance(attempt.operation_type, OperationType)
        or type(precheck.rule_ambiguity) is not bool
    ):
        return _blocked(ReasonCode.EVALUATION_MISMATCH)
    if precheck.denials:
        return DecisionDraft(Action.BLOCK, UNSCORED_BLOCK_RANK, precheck.denials, ())
    if not within_deadlines(context, now):
        return _blocked(ReasonCode.DEADLINE_EXCEEDED)
    if evaluation is None:
        return _blocked(ReasonCode.REQUIRED_CHECK_FAILED)
    if evaluation.precheck != precheck or not isinstance(evaluation.status, Readiness):
        return _blocked(ReasonCode.EVALUATION_MISMATCH)
    signals = _validated_signals(evaluation, attempt, now, reusable)
    if signals is None:
        return _blocked(ReasonCode.EVALUATION_MISMATCH)
    if evaluation.status is Readiness.UNAVAILABLE and not signals:
        return _blocked(ReasonCode.DETECTOR_UNAVAILABLE)

    ranks: dict[DetectorId, int] = {}
    for check in evaluation.plan:
        signal = signals.get(check.detector_id)
        if signal is None:
            if check.required:
                return _blocked(ReasonCode.REQUIRED_CHECK_FAILED, evaluation.signals)
            continue
        if isinstance(signal.result, CheckFailure):
            if check.required:
                reason = _FAILURE_REASONS.get(signal.result.reason_code, ReasonCode.REQUIRED_CHECK_FAILED)
                return _blocked(reason, evaluation.signals)
        else:
            ranks[check.detector_id] = signal.result.score
    if evaluation.status is Readiness.UNAVAILABLE:
        return _blocked(ReasonCode.DETECTOR_UNAVAILABLE, evaluation.signals)
    if precheck.review_required:
        review_reason = ReasonCode.INPUT_RISK_REQUIRES_REVIEW
        review_allowed = bool(profile.review_assignment_ref) and review_reason in profile.manual_review_reason_codes
        if not review_allowed:
            return _blocked(ReasonCode.REVIEW_NOT_PERMITTED, evaluation.signals)
        return DecisionDraft(Action.REVIEW, profile.thresholds.review_at,
                             (review_reason,), evaluation.signals)

    d1_signal = signals.get(DetectorId.D1)
    if d1_signal is not None and not d1_signal.required:
        # Only the verified no-coverage route can have an optional D1 score.
        rank = ranks[DetectorId.QWEN_4B]
    elif d1_signal is not None and _secret_candidate(precheck, d1_signal.result):
        # Preserve both original scores. A clean second opinion may only
        # move an isolated D1 finding to a human, never directly to ALLOW.
        second = signals[DetectorId.QWEN_4B].result
        rank = ranks[DetectorId.D1]
        if not second.categories and not second.reason_codes and second.score < profile.thresholds.block_at:
            rank = max(profile.thresholds.review_at, second.score)
    else:
        rank = risk_rank(
            attempt.operation_type,
            d1_rank=ranks.get(DetectorId.D1),
            qwen_rank=ranks.get(DetectorId.QWEN_4B),
            qwen_required=any(check.detector_id is DetectorId.QWEN_4B and check.required for check in evaluation.plan),
        )
    review_reason = ReasonCode.INPUT_RISK_REQUIRES_REVIEW
    review_allowed = bool(profile.review_assignment_ref) and review_reason in profile.manual_review_reason_codes
    action = classify_risk(rank, profile.thresholds, review_allowed=review_allowed)
    if action is Action.ALLOW:
        reason = ReasonCode.CHECKS_PASSED
    elif action is Action.REVIEW:
        reason = review_reason
    elif rank >= profile.thresholds.block_at:
        reason = ReasonCode.RISK_THRESHOLD_EXCEEDED
    else:
        reason = ReasonCode.REVIEW_NOT_PERMITTED
    return DecisionDraft(action, rank, (reason,), evaluation.signals)
