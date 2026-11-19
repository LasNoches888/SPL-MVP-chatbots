"""Local Qwen3.5-4B port, independent of a particular inference engine."""

from dataclasses import dataclass
from typing import Protocol

from detection.ports import AllowedEvaluationView, AttemptBudget
from detection.signals import Assessment, CheckFailure


@dataclass(frozen=True)
class InferenceLimits:
    max_input_tokens: int
    max_output_tokens: int

    def __post_init__(self) -> None:
        if any(type(limit) is not int or limit <= 0
               for limit in (self.max_input_tokens, self.max_output_tokens)):
            raise ValueError("INVALID_TOKEN_LIMITS")


class Qwen35_4B(Protocol):
    @property
    def version(self) -> str: ...

    def ready(self) -> bool:
        """Report whether the configured engine is ready, without generating output."""
        ...

    def analyze_input(
        self,
        allowed_view: AllowedEvaluationView,
        trusted_task: str,
        profile_version: str,
        limits: InferenceLimits,
        budget: AttemptBudget,
    ) -> Assessment | CheckFailure:
        """Validate and normalize the engine result within the shared deadline."""
        ...
