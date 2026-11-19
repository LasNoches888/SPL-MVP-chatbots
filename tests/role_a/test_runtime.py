import json
import time
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

from detection.ports import AllowedEvaluationView, AllowedFragment, AttemptBudget
from detection.signals import Assessment, Category, CheckFailure, DetectorId, FailureCode, FindingCode, TechnicalStatus
from detection.worker import InferenceWorker, TIMEOUT, UNAVAILABLE
from ml.adapter import QwenAdapter
from ml.ports import InferenceLimits
from policy.candidate import Action, CandidateThresholds, OperationType
from policy.decision import QWEN_ON_SECRET_POLICY, QWEN_ON_UNSEEN_TEXT_POLICY
from policy.ports import Attempt, EvaluationContext, OperationFacts, Readiness, ReasonCode, ReviewBinding, TrustedProfile
from policy.rules import ArgumentRule, Rules, ToolRule, ValueType
from policy.runtime import RoleAPolicy


class ScriptedDetector:
    """Returns explicitly configured synthetic results and counts backend calls."""

    def __init__(self, version, result):
        self.version = version
        self.result = result
        self.calls = 0

    def ready(self):
        return True

    def evaluate(self, view, profile_version, budget):
        self.calls += 1
        return self.result

    def analyze_input(self, view, trusted_task, profile_version, limits, budget):
        self.calls += 1
        return self.result


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 20, 10, tzinfo=UTC)
        self.attempt = Attempt(
            "service", "client", "operation", 1, OperationType.INPUT, "a" * 64, "first",
            self.now, self.now + timedelta(seconds=15), self.now + timedelta(minutes=10), True,
        )
        self.profile = TrustedProfile(
            "service", "profile", "1", "candidate", "rules", "d1-test", "qwen-test",
            CandidateThresholds(40, 80, 30, 69),
            frozenset({ReasonCode.INPUT_RISK_REQUIRES_REVIEW}), "operators",
        )
        self.context = EvaluationContext(
            self.attempt, self.profile, AttemptBudget(time.monotonic() + 30),
            b'"Synthetic case"', OperationFacts(True, True), (("fragment", "evidence"),),
        )
        self.view = AllowedEvaluationView((AllowedFragment("fragment", "Synthetic case"),))
        self.d1 = ScriptedDetector("d1-test", Assessment(12))
        self.qwen = ScriptedDetector("qwen-test", Assessment(50))
        worker = InferenceWorker(workers=1, queued=0)
        self.addCleanup(worker.close)
        self.policy = RoleAPolicy(
            Rules("rules", frozenset(OperationType), (
                ToolRule("send_test_message", (
                    ArgumentRule("recipient", ValueType.STRING, frozenset({"test-recipient"})),
                    ArgumentRule("text", ValueType.STRING),
                ), "recipient"),
            ), frozenset({"test-recipient"}), frozenset({"secret"})),
            d1=self.d1, qwen=self.qwen, limits=InferenceLimits(128, 32), worker=worker, clock=lambda: self.now,
        )

    def run_attempt(self, context=None):
        context = context or self.context
        precheck = self.policy.precheck(context)
        evaluation = self.policy.evaluate(context, self.view, precheck)
        return self.policy.decide(context, precheck, evaluation), evaluation

    def test_hard_rules_run_before_any_detector(self):
        tool_attempt = replace(self.attempt, operation_type=OperationType.TOOL_CALL)
        output_attempt = replace(self.attempt, operation_type=OperationType.OUTPUT)
        for context, reason in (
            (replace(self.context, facts=OperationFacts(False, True)), ReasonCode.RIGHTS_DENIED),
            (replace(self.context, facts=OperationFacts(True, False)), ReasonCode.LOCAL_CHECK_REQUIRED),
            (replace(self.context, normalized_parameters=b'{"outer":{"SECRET":"synthetic"}}'),
             ReasonCode.PARAMETERS_DENIED),
            (replace(self.context, normalized_parameters=b'{"a":0,"a":1}'), ReasonCode.PARAMETERS_DENIED),
            (replace(self.context, attempt=tool_attempt,
                     normalized_parameters=b'{"tool":"other","arguments":{}}'), ReasonCode.TOOL_DENIED),
            (replace(self.context, attempt=tool_attempt,
                     normalized_parameters=b'{"tool":"send_test_message","arguments":{"recipient":"other","text":"x"}}'),
             ReasonCode.DESTINATION_DENIED),
            (replace(self.context, attempt=tool_attempt,
                     normalized_parameters=b'{"tool":"send_test_message","arguments":{"recipient":"test-recipient"}}'),
             ReasonCode.PARAMETERS_DENIED),
            (replace(self.context, attempt=output_attempt), ReasonCode.OUTPUT_BUFFER_REQUIRED),
            (replace(self.context, attempt=output_attempt, facts=OperationFacts(True, True, True, "other")),
             ReasonCode.DESTINATION_DENIED),
        ):
            with self.subTest(reason=reason):
                draft, evaluation = self.run_attempt(context)
                self.assertEqual((draft.action, draft.reasons), (Action.BLOCK, (reason,)))
                self.assertEqual(evaluation.signals, ())
        self.assertEqual((self.d1.calls, self.qwen.calls), (0, 0))

    def test_deterministic_tool_call_and_output(self):
        tool_attempt = replace(self.attempt, operation_type=OperationType.TOOL_CALL)
        context = replace(self.context, attempt=tool_attempt,
                          normalized_parameters=b'{"tool":"send_test_message","arguments":{"recipient":"test-recipient","text":"x"}}')
        self.assertEqual(self.run_attempt(context)[0].action, Action.ALLOW)
        downgraded = replace(context, attempt=replace(tool_attempt, critical=False))
        self.assertEqual(self.run_attempt(downgraded)[0].reasons, (ReasonCode.RIGHTS_DENIED,))
        output = replace(self.context, attempt=replace(self.attempt, operation_type=OperationType.OUTPUT),
                         facts=OperationFacts(True, True, True, "test-recipient"))
        self.assertEqual(self.run_attempt(output)[0].action, Action.ALLOW)
        self.assertEqual((self.d1.calls, self.qwen.calls), (0, 0))

    def test_runtime_matrix_of_thirty_synthetic_actions(self):
        for expected, scores in ((Action.ALLOW, range(10, 20)), (Action.REVIEW, range(40, 50)),
                                 (Action.BLOCK, range(80, 90))):
            for i, rank in enumerate(scores):
                with self.subTest(action=expected, rank=rank):
                    attempt = replace(self.attempt, operation_type=(OperationType.INPUT, OperationType.TOOL_RESULT)[i % 2])
                    self.d1.result = Assessment(rank)
                    self.qwen.result = Assessment(rank)
                    draft, evaluation = self.run_attempt(replace(self.context, attempt=attempt))
                    self.assertEqual((draft.action, draft.risk_score), (expected, rank))
                    self.assertEqual(len(evaluation.signals), 2 if expected is Action.REVIEW else 1)

    def test_runtime_handoff_examples(self):
        path = Path(__file__).resolve().parents[2] / "contracts/role-a/examples/runtime-cases.json"
        for case in json.loads(path.read_bytes())["cases"]:
            with self.subTest(case=case["id"]):
                self.d1.result = Assessment(case["d1"]) if case["d1"] is not None else None
                self.qwen.result = TIMEOUT if case["qwen"] == "TIMEOUT" else (
                    Assessment(case["qwen"]) if case["qwen"] is not None else None
                )
                self.d1.calls = self.qwen.calls = 0
                attempt = replace(self.attempt, operation_type=OperationType(case["operation"]))
                context = replace(self.context, attempt=attempt, facts=OperationFacts(**case["facts"]),
                                  normalized_parameters=json.dumps(case["parameters"]).encode())
                draft, _ = self.run_attempt(context)
                self.assertEqual((draft.action.value, [reason.value for reason in draft.reasons]),
                                 (case["action"], [case["reason"]]))
                self.assertEqual([self.d1.calls, self.qwen.calls], case["calls"])

    def test_optional_and_required_model_timeout(self):
        self.qwen.result = TIMEOUT
        context = replace(self.context, profile=replace(self.profile, optional_qwen_ms=150))
        draft, evaluation = self.run_attempt(context)
        self.assertEqual((draft.action, evaluation.status, evaluation.signals[1].required),
                         (Action.ALLOW, Readiness.DEGRADED, False))
        self.d1.result = Assessment(57)
        draft, evaluation = self.run_attempt(context)
        self.assertEqual((draft.action, draft.reasons, evaluation.signals[1].required),
                         (Action.BLOCK, (ReasonCode.DETECTOR_TIMEOUT,), True))
        self.qwen.ready = lambda: False
        draft, evaluation = self.run_attempt(context)
        self.assertEqual((draft.action, draft.reasons),
                         (Action.BLOCK, (ReasonCode.DETECTOR_UNAVAILABLE,)))
        self.d1.result = Assessment(12)
        draft, evaluation = self.run_attempt(context)
        self.assertEqual((draft.action, evaluation.status, self.policy.ready(context.profile).status),
                         (Action.ALLOW, Readiness.DEGRADED, Readiness.UNAVAILABLE))

    def test_missing_model_is_evaluated_only_on_its_route(self):
        self.policy.qwen = None
        health = self.policy.ready(self.profile)
        self.assertEqual(health.status, Readiness.UNAVAILABLE)
        self.assertEqual([(d.detector_id, d.verified_version, d.ready) for d in health.detectors],
                         [(DetectorId.D1, "d1-test", True), (DetectorId.QWEN_4B, None, False)])
        self.assertEqual(self.d1.calls, 0)
        output = replace(self.context, attempt=replace(self.attempt, operation_type=OperationType.OUTPUT),
                         facts=OperationFacts(True, True, True, "test-recipient"))
        self.assertEqual(self.run_attempt(output)[0].action, Action.BLOCK)
        self.assertEqual(self.run_attempt()[0].action, Action.ALLOW)
        context = replace(self.context, profile=replace(self.profile, optional_qwen_ms=150))
        draft, evaluation = self.run_attempt(context)
        self.assertEqual((draft.action, evaluation.status), (Action.ALLOW, Readiness.DEGRADED))
        self.assertEqual(evaluation.signals[-1].result, UNAVAILABLE)
        self.d1.result = Assessment(57)
        draft, evaluation = self.run_attempt(context)
        self.assertEqual((draft.action, draft.reasons), (Action.BLOCK, (ReasonCode.DETECTOR_UNAVAILABLE,)))
        self.assertTrue(evaluation.signals[-1].required)
        self.policy.d1 = None
        draft, evaluation = self.run_attempt()
        self.assertEqual(draft.reasons, (ReasonCode.DETECTOR_UNAVAILABLE,))
        self.assertEqual(evaluation.signals[0].result, UNAVAILABLE)

    def test_engine_availability_and_scoped_evidence(self):
        self.d1.result = Assessment(57, (Category.JAILBREAK,), (FindingCode.SAFEGUARD_BYPASS_REQUEST,), ("fragment",))
        draft, evaluation = self.run_attempt()
        self.assertEqual(draft.action, Action.REVIEW)
        self.assertEqual(evaluation.signals[0].result.evidence_refs, ("evidence",))
        draft, _ = self.run_attempt(replace(self.context, evidence_by_fragment=(("other", "evidence"),)))
        self.assertEqual(draft.reasons, (ReasonCode.REQUIRED_CHECK_FAILED,))
        self.qwen.version = "different-model"
        self.assertEqual(self.policy.ready(self.profile).status, Readiness.UNAVAILABLE)
        self.assertEqual(self.run_attempt()[0].reasons, (ReasonCode.DETECTOR_UNAVAILABLE,))

    def test_unseen_text_requires_scoped_qwen_result_under_new_policy(self):
        self.d1.result = CheckFailure(TechnicalStatus.OK, FailureCode.D1_NO_KNOWN_FEATURES)
        baseline, _ = self.run_attempt()
        self.assertEqual((baseline.action, baseline.reasons, self.qwen.calls),
                         (Action.BLOCK, (ReasonCode.INSUFFICIENT_REQUIRED_DATA,), 0))
        context = replace(self.context, profile=replace(self.profile, policy_version=QWEN_ON_UNSEEN_TEXT_POLICY))
        for result, action in ((Assessment(12), Action.ALLOW), (Assessment(57), Action.REVIEW),
                               (Assessment(93), Action.BLOCK), (UNAVAILABLE, Action.BLOCK),
                               (TIMEOUT, Action.BLOCK)):
            with self.subTest(result=result):
                self.qwen.result = result
                draft, evaluation = self.run_attempt(context)
                self.assertEqual(draft.action, action)
                self.assertEqual([s.required for s in draft.detector_signals], [False, True])
                self.assertIsNone(draft.detector_signals[0].to_wire()['score'])
                if isinstance(result, Assessment):
                    self.assertEqual(draft.risk_score, result.score)
                for missing in (evaluation.signals[:1], evaluation.signals[1:]):
                    incomplete = replace(evaluation, signals=missing)
                    stopped = self.policy.decide(context, evaluation.precheck, incomplete)
                    self.assertEqual(stopped.action, Action.BLOCK)

    def test_secret_disagreement_requires_review_at_baseline_thresholds(self):
        finding = Assessment(100, (Category.SECRET_DISCLOSURE_REQUEST,),
                             (FindingCode.SECRET_DISCLOSURE_REQUEST,), ("fragment",))
        self.d1.result = finding
        self.profile = replace(self.profile, policy_version="vm-v1", thresholds=CandidateThresholds(50, 80, 9, 79))
        original = replace(self.context, profile=self.profile)
        self.assertEqual((self.run_attempt(original)[0].action, self.qwen.calls), (Action.BLOCK, 0))
        self.profile = replace(self.profile, policy_version=QWEN_ON_SECRET_POLICY)
        ctx = replace(original, profile=self.profile)
        for result, action in ((Assessment(0), Action.REVIEW), (Assessment(79), Action.REVIEW),
                               (Assessment(80), Action.BLOCK), (replace(finding, score=25), Action.BLOCK),
                               (TIMEOUT, Action.BLOCK), (UNAVAILABLE, Action.BLOCK)):
            self.qwen.result = result
            draft, ev = self.run_attempt(ctx)
            self.assertEqual(draft.action, action)
            self.assertEqual([s.required for s in ev.signals], [True, True])
            self.assertEqual(ev.signals[0].result.score, 100)
            self.assertEqual(self.policy.decide(ctx, ev.precheck, replace(ev, signals=ev.signals[:1])).action,
                             Action.BLOCK)
        self.qwen.result = Assessment(0)
        denied = replace(ctx, profile=replace(self.profile, review_assignment_ref=None))
        self.assertEqual(self.run_attempt(denied)[0].action, Action.BLOCK)
        self.d1.result = replace(finding, categories=(Category.SECRET_DISCLOSURE_REQUEST, Category.JAILBREAK))
        draft, ev = self.run_attempt(ctx)
        self.assertEqual((draft.action, len(ev.signals)), (Action.BLOCK, 1))
        continued, binding, ev = self.approved_review(qwen_ttl=1, d1_result=finding)
        self.assertEqual(binding.original_draft.risk_score, 50)
        self.assertEqual(self.policy.revalidate(continued, self.view, binding, ev).action, Action.ALLOW)
        self.qwen.result = finding
        self.assertEqual(self.policy.revalidate(continued, self.view, binding, ev).action, Action.BLOCK)

    def test_unseen_text_policy_stops_on_other_d1_failures(self):
        context = replace(self.context, profile=replace(self.profile, policy_version=QWEN_ON_UNSEEN_TEXT_POLICY))
        for failure in (CheckFailure(TechnicalStatus.OK, FailureCode.INSUFFICIENT_DATA), TIMEOUT, UNAVAILABLE,
                        CheckFailure(TechnicalStatus.ERROR, FailureCode.INVALID_DETECTOR_OUTPUT)):
            self.d1.result = failure
            draft, _ = self.run_attempt(context)
            self.assertEqual((draft.action, self.qwen.calls), (Action.BLOCK, 0))

    def approved_review(self, *, d1_ttl=60, qwen_ttl=60, d1_result=Assessment(57)):
        self.d1.result = d1_result
        profile = replace(self.profile, signal_ttl_seconds=((DetectorId.D1, d1_ttl), (DetectorId.QWEN_4B, qwen_ttl)))
        first = replace(self.context, profile=profile)
        draft, evaluation = self.run_attempt(first)
        self.assertEqual(draft.action, Action.REVIEW)
        opened = self.now
        self.now += timedelta(seconds=16)
        review = ReviewBinding(
            "review-1", self.attempt, profile, opened + timedelta(seconds=90), "operator", True,
            "APPROVED_PENDING_VALIDATION", opened, self.now, True, draft,
        )
        attempt = replace(self.attempt, attempt_id="second", review_id=review.review_id, accepted_at=self.now,
                          deadline_at=self.now + timedelta(seconds=15))
        return replace(first, attempt=attempt), review, evaluation

    def test_review_reruns_abstaining_d1_before_reusing_qwen(self):
        self.profile = replace(self.profile, policy_version=QWEN_ON_UNSEEN_TEXT_POLICY)
        unseen = CheckFailure(TechnicalStatus.OK, FailureCode.D1_NO_KNOWN_FEATURES)
        context, review, evaluation = self.approved_review(d1_result=unseen)
        draft = self.policy.revalidate(context, self.view, review, evaluation)
        self.assertEqual((draft.action, draft.reasons), (Action.ALLOW, (ReasonCode.REVIEW_APPROVED,)))
        self.assertEqual((self.d1.calls, self.qwen.calls), (2, 1))
        self.d1.result = UNAVAILABLE
        draft = self.policy.revalidate(context, self.view, review, evaluation)
        self.assertEqual((draft.action, draft.reasons), (Action.BLOCK, (ReasonCode.DETECTOR_UNAVAILABLE,)))

    def test_fresh_signals_reused_after_fifteen_seconds(self):
        context, review, evaluation = self.approved_review()
        draft = self.policy.revalidate(context, self.view, review, evaluation)
        self.assertEqual((draft.action, draft.reasons), (Action.ALLOW, (ReasonCode.REVIEW_APPROVED,)))
        self.assertEqual(draft.detector_signals, evaluation.signals)
        self.assertEqual((self.d1.calls, self.qwen.calls), (1, 1))
        self.assertEqual(self.run_attempt(context)[0].action, Action.BLOCK)

    def test_only_stale_detector_reruns_and_new_basis_holds(self):
        context, review, evaluation = self.approved_review(qwen_ttl=16)
        self.qwen.result = Assessment(64)
        draft = self.policy.revalidate(context, self.view, review, evaluation)
        self.assertEqual((draft.action, draft.risk_score), (Action.REVIEW, 64))
        self.assertEqual((self.d1.calls, self.qwen.calls), (1, 2))

    def test_reused_signal_expiring_while_qwen_runs_blocks(self):
        context, review, evaluation = self.approved_review(d1_ttl=17, qwen_ttl=16)
        original = self.qwen.analyze_input

        def qwen(*args):
            self.now += timedelta(seconds=2)
            return original(*args)

        self.qwen.analyze_input = qwen
        draft = self.policy.revalidate(context, self.view, review, evaluation)
        self.assertEqual((draft.action, draft.reasons), (Action.BLOCK, (ReasonCode.EVALUATION_MISMATCH,)))
        self.assertEqual((self.d1.calls, self.qwen.calls), (1, 2))

    def test_approval_never_overrides_revocation_or_mandatory_failure(self):
        context, review, evaluation = self.approved_review(qwen_ttl=10)
        for updated_context, updated_review, reason in (
            (context, replace(review, snapshot_retained=False), ReasonCode.SNAPSHOT_MISSING),
            (context, replace(review, actor_still_authorized=False), ReasonCode.RIGHTS_DENIED),
            (replace(context, facts=OperationFacts(False, True)), review, ReasonCode.RIGHTS_DENIED),
            (replace(context, profile=replace(context.profile, profile_version="2")), review, ReasonCode.PROFILE_CHANGED),
            (replace(context, attempt=replace(context.attempt, operation_revision=2)), review, ReasonCode.REVIEW_INVALID),
            (replace(context, attempt=replace(context.attempt, parameters_digest="b" * 64)), review, ReasonCode.REVIEW_INVALID),
            (replace(context, attempt=replace(context.attempt, operation_expires_at=self.now + timedelta(minutes=3))),
             review, ReasonCode.REVIEW_INVALID),
            (context, replace(review, review_expires_at=self.now), ReasonCode.REVIEW_INVALID),
            (context, replace(review, state="RESOLVED"), ReasonCode.REVIEW_INVALID),
        ):
            with self.subTest(reason=reason):
                draft = self.policy.revalidate(updated_context, self.view, updated_review, evaluation)
                self.assertEqual((draft.action, draft.reasons), (Action.BLOCK, (reason,)))
        self.assertEqual((self.d1.calls, self.qwen.calls), (1, 1))
        self.qwen.result = TIMEOUT
        draft = self.policy.revalidate(context, self.view, review, evaluation)
        self.assertEqual((draft.action, draft.reasons), (Action.BLOCK, (ReasonCode.DETECTOR_TIMEOUT,)))


class EngineTests(unittest.TestCase):
    def test_qwen_retries_only_invalid_output_once_with_same_budget(self):
        calls = []
        valid = b'{"score":12,"categories":[],"reason_codes":[],"evidence_refs":[]}'

        class Engine:
            def generate_json(self, messages, limits, budget, *, retry_invalid_json):
                calls.append((budget, retry_invalid_json, messages))
                return valid if retry_invalid_json else b'{"action":"ALLOW"}'

        budget = AttemptBudget(time.monotonic() + 1)
        result = QwenAdapter("test-qwen", Engine()).analyze_input(
            AllowedEvaluationView((AllowedFragment("f", "Example"),)), "rules", "1", InferenceLimits(8, 8), budget
        )
        self.assertEqual(result, Assessment(12))
        self.assertEqual([(b, retry) for b, retry, _ in calls], [(budget, False), (budget, True)])
        self.assertEqual(calls[0][2], calls[1][2])
        self.assertEqual([msg.role for msg in calls[0][2]], ["system", "user"])

    def test_expired_queued_jobs_cannot_accumulate(self):
        worker = InferenceWorker(workers=1, queued=1)
        release, started, queued_started = Event(), Event(), Event()

        def running():
            started.set()
            release.wait(timeout=2)
            return Assessment(1)

        try:
            first = worker.call(running, AttemptBudget(time.monotonic() + 0.1))
            self.assertTrue(started.is_set())
            second = worker.call(queued_started.set, AttemptBudget(time.monotonic() + 0.05))
            third = worker.call(lambda: Assessment(1), AttemptBudget(time.monotonic() + 0.05))
            self.assertEqual((first, second, third), (TIMEOUT, TIMEOUT, UNAVAILABLE))
        finally:
            release.set()
            worker.close()
        self.assertFalse(queued_started.is_set())
