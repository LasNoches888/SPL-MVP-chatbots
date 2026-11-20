from __future__ import annotations

"""Compose the authenticated B request with the K4/K5 runtime."""

from dataclasses import dataclass
from datetime import UTC, datetime
from hmac import compare_digest

from pydantic import TypeAdapter

from detection.ports import AllowedEvaluationView, AllowedFragment, AttemptBudget
from detection.signals import Assessment as Finding, DetectorId
from policy.candidate import Action, OperationType, TEXT_OPERATIONS
from policy.ports import (
    Attempt, DecisionDraft, Evaluation, EvaluationContext, OperationFacts, Readiness, ReasonCode, ReviewBinding,
    TrustedProfile,
)
from policy.runtime import RoleAPolicy
from src.spl.ingestion.policy import Assessment, RuntimeSignal, blocked
from src.spl.ingestion.wire import DecisionRequest, canonical, epoch


@dataclass(frozen=True)
class ReviewState:
    evaluation: Evaluation
    draft: DecisionDraft
    snapshot_tag: str


_REVIEW_STATE = TypeAdapter(ReviewState)


@dataclass(frozen=True)
class RuntimePolicies:
    """Serve several pinned profiles for one service in a single runtime process."""

    policies: dict[str, RuntimePolicy]

    def __post_init__(self):
        if not self.policies:
            raise ValueError('NO_RUNTIME_PROFILES')

    @property
    def profile(self):
        return next(iter(self.policies.values())).profile

    @property
    def profile_ids(self):
        return frozenset(self.policies)

    def ready(self, profile):
        policy = self.policies.get(profile.get('profile_id'))
        return bool(policy and policy.ready(profile))

    def assess(self, request, profile, *, received_at, budget_end, snapshot_tag, review, review_state):
        policy = self.policies.get(profile.get('profile_id'))
        if policy is None:
            return blocked(ReasonCode.POLICY_UNAVAILABLE.value), None
        return policy.assess(request, profile, received_at=received_at, budget_end=budget_end,
                             snapshot_tag=snapshot_tag, review=review, review_state=review_state)

    def replace_primary(self, primary):
        updated = dict(self.policies)
        first = next(iter(updated))
        updated[first] = primary
        return RuntimePolicies(updated)


@dataclass(frozen=True)
class RuntimePolicy:
    """Pin an approved profile and the registered synthetic SDK path at deployment."""

    runtime: RoleAPolicy
    profile: TrustedProfile
    client_instance_id: str
    commit_reserve_seconds: float = 0.5

    def __post_init__(self):
        if not 0 < self.commit_reserve_seconds < 15:
            raise ValueError('INVALID_COMMIT_RESERVE')

    def ready(self, profile: dict) -> bool:
        expected = self.profile
        return (
            profile['service_id'] == expected.service_id
            and profile['client_instance_id'] == self.client_instance_id
            and profile['profile_id'] == expected.profile_id
            and profile['profile_version'] == expected.profile_version
            and profile['policy_version'] == expected.policy_version
            and profile['review_threshold'] == expected.thresholds.review_at
            and self.runtime.ready(expected).status is Readiness.OK
        )

    def assess(
        self, request: DecisionRequest, profile: dict, *, received_at: float, budget_end: float,
        snapshot_tag: str, review: dict | None, review_state: dict | None,
    ) -> tuple[Assessment, dict | None]:
        operation = OperationType(request.operation_type)
        payload = request.payload_redacted
        if request.sensitivity != 'SYNTHETIC' or not isinstance(payload, dict):
            return blocked(ReasonCode.PARAMETERS_DENIED.value), None
        if operation in TEXT_OPERATIONS and (payload.keys() != {'text'} or not isinstance(payload['text'], str)):
            return blocked(ReasonCode.PARAMETERS_DENIED.value), None
        destination = None
        output_buffered = False
        if operation is OperationType.OUTPUT:
            if payload.keys() != {'recipient', 'text'} or not isinstance(payload['text'], str):
                return blocked(ReasonCode.OUTPUT_BUFFER_REQUIRED.value), None
            if not isinstance(payload['recipient'], str) or payload['recipient'] not in profile['recipients']:
                return blocked(ReasonCode.DESTINATION_DENIED.value), None
            destination = payload['recipient']
            output_buffered = request.metadata == {'output_buffer': 'complete-v1'}

        normalized = canonical(payload)
        attempt = Attempt(
            request.service_id, request.client_instance_id, request.operation_id, request.operation_revision,
            operation, request.parameters_digest, request.attempt_id, datetime.fromtimestamp(received_at, UTC),
            datetime.fromtimestamp(epoch(request.deadline_at), UTC),
            datetime.fromtimestamp(epoch(request.operation_expires_at), UTC), True, review_id=request.review_id,
        )
        fragments = (AllowedFragment('text', payload['text']),) if operation in TEXT_OPERATIONS else ()
        evidence = (('text', 'fragment-' + snapshot_tag[:48]),) if fragments else ()
        context = EvaluationContext(
            attempt, self.profile, AttemptBudget(budget_end - self.commit_reserve_seconds), normalized,
            # The provisioned SDK signs this metadata after consuming the stream.
            OperationFacts(rights_granted=True, local_checks_passed=True, output_buffer_complete=output_buffered,
                           output_destination=destination), evidence,
        )
        view = AllowedEvaluationView(fragments)
        if review is not None:
            return self._continue(context, view, review, review_state, snapshot_tag), None

        checked = self.runtime.precheck(context)
        evaluation = None if checked.denials else self.runtime.evaluate(context, view, checked)
        draft = self.runtime.decide(context, checked, evaluation)
        state = (_REVIEW_STATE.dump_python(ReviewState(evaluation, draft, snapshot_tag), mode='json')
                 if draft.action is Action.REVIEW and evaluation is not None else None)
        return self._result(draft, evaluation.qwen_inference_ms if evaluation else None), state

    def _continue(self, context, view, review, raw_state, snapshot_tag):
        if raw_state is None:
            return blocked(ReasonCode.REVIEW_INVALID.value)
        state = _REVIEW_STATE.validate_python(raw_state)
        if not compare_digest(state.snapshot_tag, snapshot_tag):
            return blocked(ReasonCode.REVIEW_INVALID.value)
        original = state.evaluation.precheck
        binding = ReviewBinding(
            review['review_id'], original.attempt, original.profile,
            datetime.fromtimestamp(epoch(review['expires_at']), UTC), review['actor'], True, review['state'],
            datetime.fromisoformat(review['opened_at']), datetime.fromisoformat(review['approved_at']), True, state.draft,
        )
        return self._result(self.runtime.revalidate(context, view, binding, state.evaluation))

    def _result(self, draft: DecisionDraft, qwen_inference_ms: int | None = None) -> Assessment:
        signals = []
        for signal in draft.detector_signals:
            wire = signal.to_wire()
            status = wire['technical_status'] if isinstance(signal.result, Finding) else (
                'TIMEOUT' if wire['technical_status'] == 'TIMEOUT' else 'ERROR'
            )
            timing = qwen_inference_ms if signal.detector_id is DetectorId.QWEN_4B else None
            signals.append(RuntimeSignal(detector=signal.detector_id.value, status=status, score=wire['score'],
                                         detail=wire, inference_ms=timing))
        return Assessment(action=draft.action.value, risk_score=draft.risk_score,
                          reasons=[reason.value for reason in draft.reasons], detector_signals=signals,
                          model_versions={'D1': self.profile.d1_version, 'QWEN_4B': self.profile.qwen_version})
