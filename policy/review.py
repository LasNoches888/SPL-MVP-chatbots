"""Recheck an approval against the original snapshot and the current attempt."""

from dataclasses import replace
from datetime import datetime, timedelta

from detection.signals import Assessment, DetectorId, DetectorSignal, is_identifier
from policy.candidate import Action
from policy.decision import _validated_signals, attempt_ends
from policy.ports import DecisionDraft, Evaluation, EvaluationContext, Readiness, ReasonCode, ReviewBinding


def review_denial(
    context: EvaluationContext, review: ReviewBinding, previous: Evaluation, *, now: datetime
) -> ReasonCode | None:
    attempt, original = context.attempt, review.original_attempt
    if review.snapshot_retained is not True:
        return ReasonCode.SNAPSHOT_MISSING
    if review.actor_still_authorized is not True:
        return ReasonCode.RIGHTS_DENIED
    if review.original_profile != context.profile:
        return ReasonCode.PROFILE_CHANGED
    if (
        not is_identifier(review.review_id)
        or attempt.review_id != review.review_id
        or attempt.attempt_id == original.attempt_id
        or attempt.snapshot_binding() != original.snapshot_binding()
        or not review.approved_actor_id
        or review.state != "APPROVED_PENDING_VALIDATION"
    ):
        return ReasonCode.REVIEW_INVALID
    times = (review.opened_at, review.approved_at, review.review_expires_at, original.accepted_at,
             *attempt_ends(original))
    if (
        any(value.utcoffset() != timedelta(0) for value in times)
        or not original.accepted_at <= review.opened_at < min(attempt_ends(original))
        or not review.opened_at <= review.approved_at <= attempt.accepted_at <= now < review.review_expires_at
        or review.review_expires_at > original.operation_expires_at
        or (original.task_contract_expires_at is not None
            and review.review_expires_at > original.task_contract_expires_at)
    ):
        return ReasonCode.REVIEW_INVALID
    draft = review.original_draft
    if (
        draft.action is not Action.REVIEW
        or draft.reasons != (ReasonCode.INPUT_RISK_REQUIRES_REVIEW,)
        or previous.precheck.attempt != original
        or previous.precheck.profile != review.original_profile
        or previous.precheck.denials
        or previous.status is Readiness.UNAVAILABLE
        or draft.detector_signals != previous.signals
        or _validated_signals(previous, original, review.opened_at, ()) is None
    ):
        return ReasonCode.REVIEW_INVALID
    return None


def fresh_signals(
    context: EvaluationContext, previous: Evaluation, *, now: datetime,
) -> dict[DetectorId, DetectorSignal]:
    ttl = dict(context.profile.signal_ttl_seconds)
    return {
        signal.detector_id: signal
        for signal in previous.signals
        if isinstance(signal.result, Assessment)
        and 0 <= (now - signal.evaluated_at).total_seconds() < ttl.get(signal.detector_id, 0)
    }


def apply_approval(draft: DecisionDraft, original: DecisionDraft) -> DecisionDraft:
    if draft.action is not Action.REVIEW or (draft.risk_score, draft.reasons) != (original.risk_score, original.reasons):
        return draft
    def basis(value):
        return {
            signal.detector_id: (signal.detector_version, signal.result)
            for signal in value.detector_signals if isinstance(signal.result, Assessment)
        }
    if basis(draft) != basis(original):
        return draft
    return replace(draft, action=Action.ALLOW, reasons=(ReasonCode.REVIEW_APPROVED,))
