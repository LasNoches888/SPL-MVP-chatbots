"""Engine-neutral Qwen port implementation; the engine is supplied by deployment."""

from dataclasses import dataclass, field
from typing import Protocol

from detection.ports import AllowedEvaluationView, AttemptBudget
from detection.signals import Assessment, CheckFailure, FailureCode
from detection.worker import TIMEOUT
from ml.ports import InferenceLimits
from ml.prompt import ChatMessage, analysis_messages
from ml.validation import validate_analysis


class LocalEngine(Protocol):
    def ready(self) -> bool: ...

    def generate_json(
        self, messages: tuple[ChatMessage, ...], limits: InferenceLimits, budget: AttemptBudget,
        *, retry_invalid_json: bool,
    ) -> bytes | CheckFailure: ...


@dataclass(frozen=True)
class QwenAdapter:
    version: str
    engine: LocalEngine = field(repr=False)

    def ready(self) -> bool:
        return self.engine.ready()

    def analyze_input(
        self, allowed_view: AllowedEvaluationView, trusted_task: str, profile_version: str,
        limits: InferenceLimits, budget: AttemptBudget,
    ) -> Assessment | CheckFailure:
        ids = frozenset(fragment.fragment_id for fragment in allowed_view.fragments)
        messages = analysis_messages(allowed_view, trusted_task, profile_version)
        for retry in (False, True):
            if budget.seconds_remaining() <= 0:
                return TIMEOUT
            raw = self.engine.generate_json(
                messages, limits, budget, retry_invalid_json=retry
            )
            if budget.seconds_remaining() <= 0:
                return TIMEOUT
            if isinstance(raw, CheckFailure):
                return raw
            result = validate_analysis(raw, ids)
            if budget.seconds_remaining() <= 0:
                return TIMEOUT
            if not isinstance(result, CheckFailure) or result.reason_code is not FailureCode.INVALID_DETECTOR_OUTPUT:
                return result
        return result
