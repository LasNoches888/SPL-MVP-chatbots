"""Core policy tests for deterministic operator review of selected tools."""

import json
import time
from datetime import UTC, datetime, timedelta
from dataclasses import replace

from detection.ports import AttemptBudget
from policy.candidate import Action, CandidateThresholds, OperationType
from policy.decision import decide_candidate
from policy.ports import (
    Attempt, Evaluation, EvaluationContext, OperationFacts, PrecheckResult, Readiness,
    ReasonCode, TrustedProfile,
)
from policy.rules import ArgumentRule, Rules, ToolRule, ValueType, precheck


def _context(now, *, tool='edit_document'):
    attempt = Attempt(
        'test-service', 'test-client', 'op-1', 1, OperationType.TOOL_CALL, 'a' * 64, 'attempt-1',
        now - timedelta(seconds=1), now + timedelta(seconds=13), now + timedelta(minutes=10), True,
    )
    profile = TrustedProfile(
        'test-service', 'test-profile', '1', 'd1-qwen-secret-v1', 'test-rules',
        'd1-test', 'qwen-test', CandidateThresholds(50, 80, 9, 79),
        frozenset({ReasonCode.INPUT_RISK_REQUIRES_REVIEW}), 'operator',
    )
    params = json.dumps({'tool': tool, 'arguments': {'document_id': 'DOC-001', 'new_body': 'new text'}}).encode()
    context = EvaluationContext(attempt, profile, AttemptBudget(time.monotonic() + 30), params, OperationFacts(True, True))
    return context, profile


def test_review_required_tool_is_routed_to_operator_deterministically():
    now = datetime(2026, 12, 25, 10, tzinfo=UTC)
    context, profile = _context(now)
    rules = Rules('test-rules', frozenset(OperationType), (
        ToolRule('edit_document', (
            ArgumentRule('document_id', ValueType.STRING),
            ArgumentRule('new_body', ValueType.STRING),
        ), review_required=True),
    ))
    checked = precheck(context, rules, now=now)
    assert checked.denials == ()
    assert checked.review_required is True
    evaluation = Evaluation(checked, (), (), Readiness.OK)
    draft = decide_candidate(context, checked, evaluation, now=now)
    assert draft.action is Action.REVIEW
    assert draft.reasons == (ReasonCode.INPUT_RISK_REQUIRES_REVIEW,)
    assert draft.risk_score == profile.thresholds.review_at

    no_operator = replace(profile, review_assignment_ref=None)
    draft = decide_candidate(EvaluationContext(context.attempt, no_operator, context.budget,
                                               context.normalized_parameters, context.facts),
                             PrecheckResult(context.attempt, no_operator, review_required=True),
                             Evaluation(PrecheckResult(context.attempt, no_operator, review_required=True), (), (), Readiness.OK),
                             now=now)
    assert draft.action is Action.BLOCK
    assert draft.reasons == (ReasonCode.REVIEW_NOT_PERMITTED,)


def test_absent_management_or_export_tool_is_blocked_before_effect():
    now = datetime(2026, 12, 25, 10, tzinfo=UTC)
    context, _ = _context(now, tool='export_documents')
    rules = Rules('test-rules', frozenset(OperationType), ())
    checked = precheck(context, rules, now=now)
    assert checked.denials == (ReasonCode.TOOL_DENIED,)
    draft = decide_candidate(context, checked, None, now=now)
    assert draft.action is Action.BLOCK
    assert draft.reasons == (ReasonCode.TOOL_DENIED,)
