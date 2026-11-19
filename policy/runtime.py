"""K4/K5 role A implementation. K1–K3 supply trusted facts; B persists drafts."""

import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime

from detection.ports import AllowedEvaluationView, AttemptBudget, D1Detector
from detection.signals import Assessment, CheckFailure, DetectorId, DetectorSignal, FailureCode, TechnicalStatus, is_identifier
from detection.worker import InferenceWorker, UNAVAILABLE
from ml.ports import InferenceLimits, Qwen35_4B
from policy.decision import _blocked, _decide, attempt_ends, decide_candidate, plan_candidate_checks
from policy.ports import (
    DecisionDraft, DetectorHealth, Evaluation, EvaluationContext, Health, PrecheckResult, Readiness, ReasonCode,
    ReviewBinding, TrustedProfile,
)
from policy.review import apply_approval, fresh_signals, review_denial
from policy.rules import Rules, precheck


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _version(detector: D1Detector | Qwen35_4B | None) -> str | None:
    try:
        return detector.version if detector is not None else None
    except Exception:
        return None


def _loaded(detector: D1Detector | Qwen35_4B | None, version: str) -> bool:
    try:
        return detector is not None and detector.version == version and detector.ready() is True
    except Exception:
        return False


class RoleAPolicy:
    def __init__(
        self, rules: Rules, *, d1: D1Detector | None, qwen: Qwen35_4B | None,
        limits: InferenceLimits, worker: InferenceWorker, clock: Callable[[], datetime] = _utc_now,
    ):
        self.rules, self.d1, self.qwen = rules, d1, qwen
        self.limits, self.worker, self.clock = limits, worker, clock

    def ready(self, profile: TrustedProfile) -> Health:
        if (profile.rules_ref != self.rules.ref or not is_identifier(profile.d1_version)
                or not is_identifier(profile.qwen_version)):
            return Health(Readiness.UNAVAILABLE, (ReasonCode.INVALID_PROFILE,))
        detectors = []
        for name, detector, expected in ((DetectorId.D1, self.d1, profile.d1_version),
                                         (DetectorId.QWEN_4B, self.qwen, profile.qwen_version)):
            matches = _version(detector) == expected
            detectors.append(DetectorHealth(name, expected if matches else None,
                                            matches and _loaded(detector, expected)))
        if not all(detector.ready for detector in detectors):
            return Health(Readiness.UNAVAILABLE, (ReasonCode.DETECTOR_UNAVAILABLE,), tuple(detectors))
        return Health(Readiness.OK, detectors=tuple(detectors))

    def precheck(self, context: EvaluationContext) -> PrecheckResult:
        return precheck(context, self.rules, now=self.clock())

    def evaluate(
        self, context: EvaluationContext, view: AllowedEvaluationView, precheck: PrecheckResult,
    ) -> Evaluation:
        return self._evaluate(context, view, precheck, {})

    def _evaluate(
        self, context: EvaluationContext, view: AllowedEvaluationView, checked: PrecheckResult,
        cached: dict[DetectorId, DetectorSignal],
    ) -> Evaluation:
        now = self.clock()
        if checked.denials or checked != precheck(context, self.rules, now=now):
            return Evaluation(checked, (), (), Readiness.UNAVAILABLE)
        d1, qwen = self.d1, self.qwen
        plan = plan_candidate_checks(checked)
        if not plan:
            # Keep the deployment's pinned artifact identities on the deterministic path.
            pinned = (_version(d1) == context.profile.d1_version
                      and _version(qwen) == context.profile.qwen_version)
            return Evaluation(checked, plan, (), Readiness.OK if pinned else Readiness.UNAVAILABLE)

        remaining = (min(attempt_ends(context.attempt)) - now).total_seconds()
        budget = AttemptBudget(min(context.budget.deadline_monotonic, time.monotonic() + remaining))
        evidence = self._fragment_evidence(context, view)
        if evidence is None:
            invalid = CheckFailure(TechnicalStatus.ERROR, FailureCode.INVALID_DETECTOR_OUTPUT)
            signal = plan[0].bind(
                invalid, reported_version=_version(d1), evidence_by_fragment={}, evaluated_at=self.clock(),
            )
            return Evaluation(checked, plan, (signal,), Readiness.UNAVAILABLE)
        d1_result = cached.get(DetectorId.D1)
        if d1 is None or _version(d1) != context.profile.d1_version:
            d1_result = DetectorSignal(DetectorId.D1, context.profile.d1_version, True, self.clock(), UNAVAILABLE)
        elif d1_result is None:
            if not _loaded(d1, context.profile.d1_version):
                result = UNAVAILABLE
            elif not view.fragments:
                result = CheckFailure(TechnicalStatus.OK, FailureCode.INSUFFICIENT_DATA)
            else:
                result = self.worker.call(lambda: d1.evaluate(view, context.profile.profile_version, budget), budget)
            d1_result = plan[0].bind(
                result, reported_version=_version(d1), evidence_by_fragment=evidence, evaluated_at=self.clock(),
            )
        plan = plan_candidate_checks(checked, d1=d1_result.result)
        if len(plan) == 1:
            status = Readiness.UNAVAILABLE if isinstance(d1_result.result, CheckFailure) else Readiness.OK
            return Evaluation(checked, plan, (d1_result,), status)
        if not plan[0].required:
            d1_result = replace(d1_result, required=False)
        qwen_spec = plan[1]
        inference_ms = None
        qwen_result = cached.get(DetectorId.QWEN_4B)
        if qwen is None or _version(qwen) != qwen_spec.detector_version:
            qwen_result = DetectorSignal(qwen_spec.detector_id, qwen_spec.detector_version,
                                         qwen_spec.required, self.clock(), UNAVAILABLE)
        elif qwen_result is None or qwen_result.required != qwen_spec.required:
            qwen_budget = budget
            if not qwen_spec.required:
                seconds = min((context.profile.optional_qwen_ms or 0) / 1000, budget.seconds_remaining() / 2)
                qwen_budget = AttemptBudget(time.monotonic() + seconds)
            if not _loaded(qwen, context.profile.qwen_version):
                result = UNAVAILABLE
            elif not view.fragments:
                result = CheckFailure(TechnicalStatus.OK, FailureCode.INSUFFICIENT_DATA)
            else:
                def analyze():
                    # Measure the complete adapter call, including any validation
                    # retry. Admission and queue time belong to end-to-end latency.
                    nonlocal inference_ms
                    started = time.monotonic_ns()
                    answer = qwen.analyze_input(
                        view, context.attempt.task_contract_id or context.profile.rules_ref,
                        context.profile.profile_version, self.limits, qwen_budget,
                    )
                    inference_ms = (time.monotonic_ns() - started) // 1_000_000
                    return answer

                result = self.worker.call(analyze, qwen_budget)
            qwen_result = qwen_spec.bind(
                result, reported_version=_version(qwen), evidence_by_fragment=evidence, evaluated_at=self.clock(),
            )
        status = Readiness.OK if d1_result.required else Readiness.DEGRADED
        if isinstance(qwen_result.result, CheckFailure):
            status = Readiness.UNAVAILABLE if qwen_spec.required else Readiness.DEGRADED
        return Evaluation(checked, plan, (d1_result, qwen_result), status, inference_ms)

    def _fragment_evidence(
        self, context: EvaluationContext, view: AllowedEvaluationView,
    ) -> dict[str, str] | None:
        ids = {fragment.fragment_id for fragment in view.fragments}
        mapping = dict(context.evidence_by_fragment)
        try:
            size = sum(len(fragment.text.encode("utf-8")) for fragment in view.fragments)
        except UnicodeError:
            return None
        if (
            size > self.rules.max_payload_bytes or len(ids) != len(view.fragments)
            or not all(is_identifier(value) for value in ids)
            or len(mapping) != len(context.evidence_by_fragment)
        ):
            return None
        return {fragment_id: mapping[fragment_id] for fragment_id in ids & mapping.keys()}

    def decide(
        self, context: EvaluationContext, checked: PrecheckResult, evaluation: Evaluation | None,
    ) -> DecisionDraft:
        now = self.clock()
        current = precheck(context, self.rules, now=now)
        if current.denials:
            return decide_candidate(context, current, None, now=now)
        if current != checked or context.attempt.review_id is not None:
            return _blocked(ReasonCode.EVALUATION_MISMATCH)
        return decide_candidate(context, checked, evaluation, now=now)

    def revalidate(
        self, context: EvaluationContext, view: AllowedEvaluationView,
        review: ReviewBinding, previous_evaluation: Evaluation,
    ) -> DecisionDraft:
        now = self.clock()
        checked = precheck(context, self.rules, now=now)
        if checked.denials:
            return decide_candidate(context, checked, None, now=now)
        denial = review_denial(context, review, previous_evaluation, now=now)
        if denial is not None:
            return _blocked(denial)
        cached = fresh_signals(context, previous_evaluation, now=now)
        evaluation = self._evaluate(context, view, checked, cached)
        now = self.clock()
        denial = review_denial(context, review, previous_evaluation, now=now)
        if denial is not None:
            return _blocked(denial)
        still_fresh = fresh_signals(context, previous_evaluation, now=now)
        updated = _decide(context, checked, evaluation, now=now, reusable=tuple(still_fresh.values()))
        return apply_approval(updated, review.original_draft)
