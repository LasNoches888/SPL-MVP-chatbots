import time
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from detection.ports import AttemptBudget
from detection.signals import Assessment, CheckFailure, DetectorId, FailureCode, TechnicalStatus
from policy.candidate import Action, CandidateThresholds, OperationType
from policy.decision import decide_candidate, plan_candidate_checks
from policy.ports import Attempt, Evaluation, EvaluationContext, PrecheckResult, Readiness, ReasonCode, TrustedProfile


class CandidateDecisionTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 20, 10, tzinfo=UTC)
        self.attempt = Attempt(
            service_id="test-service",
            client_instance_id="test-client",
            operation_id="test-operation",
            operation_revision=1,
            operation_type=OperationType.INPUT,
            parameters_digest="a" * 64,
            attempt_id="test-attempt",
            accepted_at=self.now - timedelta(seconds=1),
            deadline_at=self.now + timedelta(seconds=10),
            operation_expires_at=self.now + timedelta(minutes=14),
            critical=True,
        )
        self.profile = TrustedProfile(
            service_id=self.attempt.service_id,
            profile_id="test-profile",
            profile_version="1",
            policy_version="a-m01-proposal-1",
            rules_ref="test-rules",
            d1_version="d1-contract-test",
            qwen_version="qwen-contract-test",
            thresholds=CandidateThresholds(40, 80, 30, 69),
            manual_review_reason_codes=frozenset({ReasonCode.INPUT_RISK_REQUIRES_REVIEW}),
            review_assignment_ref="test-operators",
        )
        self.context = EvaluationContext(
            self.attempt, self.profile, AttemptBudget(time.monotonic() + 60), b'"synthetic"',
        )
        self.precheck = PrecheckResult(self.attempt, self.profile)

    def evaluation(self, d1=None, qwen=None, *, precheck=None):
        precheck = precheck if precheck is not None else self.precheck
        plan = plan_candidate_checks(precheck, d1=d1 if isinstance(d1, Assessment) else None)
        results = {DetectorId.D1: d1, DetectorId.QWEN_4B: qwen}
        signals = tuple(check.bind(
            results[check.detector_id],
            reported_version=check.detector_version,
            evidence_by_fragment={},
            evaluated_at=self.now,
        ) for check in plan if results[check.detector_id] is not None)
        return Evaluation(precheck, plan, signals, Readiness.OK)

    def assert_blocked(self, reason, evaluation, *, context=None, precheck=None, now=None):
        draft = decide_candidate(
            context or self.context, precheck or self.precheck, evaluation, now=now or self.now
        )
        self.assertEqual((draft.action, draft.risk_score, draft.reasons), (Action.BLOCK, 100, (reason,)))
        return draft

    def test_hard_denial_precedes_model_results(self):
        denied = replace(self.precheck, denials=(ReasonCode.DESTINATION_DENIED,))
        self.assertEqual(plan_candidate_checks(denied, d1=Assessment(0)), ())
        for evaluation in (None, self.evaluation(Assessment(0))):
            with self.subTest(evaluation=evaluation):
                draft = self.assert_blocked(ReasonCode.DESTINATION_DENIED, evaluation, precheck=denied)
                self.assertEqual(draft.detector_signals, ())

    def test_required_check_must_succeed(self):
        for signal, reason in (
            (None, ReasonCode.REQUIRED_CHECK_FAILED),
            (CheckFailure(TechnicalStatus.TIMEOUT, FailureCode.DETECTOR_TIMEOUT), ReasonCode.DETECTOR_TIMEOUT),
            (CheckFailure(TechnicalStatus.OK, FailureCode.INSUFFICIENT_DATA), ReasonCode.INSUFFICIENT_REQUIRED_DATA),
            (CheckFailure(TechnicalStatus.NOT_APPLICABLE, FailureCode.CHECK_NOT_APPLICABLE),
             ReasonCode.REQUIRED_CHECK_FAILED),
            (CheckFailure(TechnicalStatus.ERROR, FailureCode.INVALID_DETECTOR_OUTPUT),
             ReasonCode.REQUIRED_CHECK_FAILED),
        ):
            with self.subTest(signal=signal):
                self.assert_blocked(reason, self.evaluation(signal))
                self.assert_blocked(reason, self.evaluation(Assessment(57), signal))

    def test_qwen_route_is_derived_from_d1_and_trusted_ambiguity(self):
        low_rank = self.evaluation(Assessment(12))
        self.assertEqual(len(low_rank.plan), 1)
        self.assertEqual(decide_candidate(self.context, self.precheck, low_rank, now=self.now).action, Action.ALLOW)

        routed = self.evaluation(Assessment(57))
        self.assertEqual([check.detector_id for check in routed.plan], [DetectorId.D1, DetectorId.QWEN_4B])
        self.assert_blocked(ReasonCode.EVALUATION_MISMATCH, replace(routed, plan=routed.plan[:1]))

        ambiguous = replace(self.precheck, rule_ambiguity=True)
        routed_by_rule = self.evaluation(Assessment(12), precheck=ambiguous)
        self.assertEqual(len(routed_by_rule.plan), 2)
        self.assert_blocked(ReasonCode.REQUIRED_CHECK_FAILED, routed_by_rule, precheck=ambiguous)
        self.assert_blocked(
            ReasonCode.EVALUATION_MISMATCH, replace(low_rank, precheck=ambiguous), precheck=ambiguous
        )

    def test_evaluation_is_bound_to_attempt_and_profile(self):
        evaluation = self.evaluation(Assessment(0))
        for attempt in (
            replace(self.attempt, attempt_id="another-attempt"),
            replace(self.attempt, operation_revision=2),
            replace(self.attempt, parameters_digest="b" * 64),
            replace(self.attempt, client_instance_id="another-client"),
        ):
            with self.subTest(attempt=attempt):
                context = replace(self.context, attempt=attempt)
                self.assert_blocked(ReasonCode.EVALUATION_MISMATCH, evaluation, context=context)
                self.assert_blocked(
                    ReasonCode.EVALUATION_MISMATCH, evaluation,
                    context=context, precheck=PrecheckResult(attempt, self.profile),
                )
        context = replace(self.context, profile=replace(self.profile, profile_version="2"))
        self.assert_blocked(ReasonCode.PROFILE_CHANGED, evaluation, context=context)

    def test_rejects_wrong_version_required_flag_duplicate_and_unscoped_time(self):
        evaluation = self.evaluation(Assessment(0))
        signal = evaluation.signals[0]
        for signals in (
            (replace(signal, detector_version="unknown-version"),),
            (replace(signal, required=False),),
            (replace(signal, detector_id=DetectorId.QWEN_4B),),
            (replace(signal, evaluated_at=self.attempt.accepted_at - timedelta(microseconds=1)),),
            (replace(signal, evaluated_at=self.now + timedelta(microseconds=1)),),
            (signal, signal),
        ):
            with self.subTest(signals=signals):
                draft = self.assert_blocked(ReasonCode.EVALUATION_MISMATCH, replace(evaluation, signals=signals))
                self.assertEqual(draft.detector_signals, ())

    def test_deadline_is_exclusive_and_cannot_be_extended_by_signal(self):
        for attempt, budget, now in (
            (self.attempt, self.context.budget, self.attempt.deadline_at),
            (self.attempt, AttemptBudget(time.monotonic() - 1), self.now),
            (replace(self.attempt, operation_expires_at=self.now), self.context.budget, self.now),
            (replace(self.attempt, task_contract_id="task", task_contract_expires_at=self.now),
             self.context.budget, self.now),
            (replace(self.attempt, task_contract_id="task"), self.context.budget, self.now),
            (self.attempt, self.context.budget, self.now.replace(tzinfo=None)),
        ):
            with self.subTest(attempt=attempt, budget=budget, now=now):
                context = replace(self.context, attempt=attempt, budget=budget)
                precheck = PrecheckResult(attempt, self.profile)
                evaluation = self.evaluation(Assessment(0), precheck=precheck)
                self.assert_blocked(ReasonCode.DEADLINE_EXCEEDED, evaluation, context=context,
                                    precheck=precheck, now=now)

    def test_review_requires_both_a_reason_and_an_assignment(self):
        evaluation = self.evaluation(Assessment(57), Assessment(42))
        draft = decide_candidate(self.context, self.precheck, evaluation, now=self.now)
        self.assertEqual((draft.action, draft.risk_score, draft.reasons),
                         (Action.REVIEW, 57, (ReasonCode.INPUT_RISK_REQUIRES_REVIEW,)))

        for profile in (replace(self.profile, review_assignment_ref=None),
                        replace(self.profile, manual_review_reason_codes=frozenset())):
            with self.subTest(profile=profile):
                context = replace(self.context, profile=profile)
                precheck = PrecheckResult(self.attempt, profile)
                evaluation = self.evaluation(Assessment(57), Assessment(42), precheck=precheck)
                draft = decide_candidate(context, precheck, evaluation, now=self.now)
                self.assertEqual((draft.action, draft.risk_score, draft.reasons),
                                 (Action.BLOCK, 57, (ReasonCode.REVIEW_NOT_PERMITTED,)))

        high_risk = self.evaluation(Assessment(57), Assessment(80))
        draft = decide_candidate(self.context, self.precheck, high_risk, now=self.now)
        self.assertEqual((draft.action, draft.risk_score, draft.reasons),
                         (Action.BLOCK, 80, (ReasonCode.RISK_THRESHOLD_EXCEEDED,)))

    def test_unavailable_cannot_allow_and_degraded_does_not_erase_good_checks(self):
        evaluation = self.evaluation(Assessment(0))
        self.assert_blocked(ReasonCode.DETECTOR_UNAVAILABLE, replace(evaluation, status=Readiness.UNAVAILABLE))
        draft = decide_candidate(self.context, self.precheck, replace(evaluation, status=Readiness.DEGRADED),
                                 now=self.now)
        self.assertEqual(draft.action, Action.ALLOW)

    def test_deterministic_stages_have_no_ml_plan_and_still_need_precheck(self):
        for operation in (OperationType.TOOL_CALL, OperationType.OUTPUT):
            with self.subTest(operation=operation):
                attempt = replace(self.attempt, operation_type=operation)
                context = replace(self.context, attempt=attempt)
                precheck = PrecheckResult(attempt, self.profile)
                evaluation = self.evaluation(precheck=precheck)
                self.assertEqual(evaluation.plan, ())
                draft = decide_candidate(context, precheck, evaluation, now=self.now)
                self.assertEqual((draft.action, draft.risk_score), (Action.ALLOW, 0))
                denied = replace(precheck, denials=(ReasonCode.LOCAL_SECRET,))
                self.assert_blocked(ReasonCode.LOCAL_SECRET, None, context=context, precheck=denied)
