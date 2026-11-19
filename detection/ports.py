"""Detector ports. The caller constructs a scoped MINIMIZED view for each check."""

import math
import time
from dataclasses import dataclass, field
from typing import Protocol

from detection.signals import Assessment, CheckFailure


@dataclass(frozen=True)
class AttemptBudget:
    """Absolute monotonic deadline within one process, shared by all checks."""

    deadline_monotonic: float

    def __post_init__(self) -> None:
        if not math.isfinite(self.deadline_monotonic):
            raise ValueError("INVALID_DEADLINE")

    def seconds_remaining(self) -> float:
        return max(0.0, self.deadline_monotonic - time.monotonic())


@dataclass(frozen=True)
class AllowedFragment:
    fragment_id: str
    text: str = field(repr=False)


@dataclass(frozen=True)
class AllowedEvaluationView:
    """Only K2/K4 may construct this ephemeral MINIMIZED representation."""

    fragments: tuple[AllowedFragment, ...] = field(repr=False)


class D1Detector(Protocol):
    """Multi-label D1 for input and tool_result. The adapter pins its revision."""

    @property
    def version(self) -> str: ...

    def ready(self) -> bool:
        """Report whether this artifact is loaded, without running inference."""
        ...

    def evaluate(
        self, allowed_view: AllowedEvaluationView, profile_version: str, budget: AttemptBudget
    ) -> Assessment | CheckFailure: ...
