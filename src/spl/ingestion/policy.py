from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from src.spl.ingestion.wire import DecisionRequest, Identifier


class Signal(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    detector: Identifier
    status: Literal['OK', 'ERROR', 'TIMEOUT', 'UNAVAILABLE']
    score: int = Field(ge=0, le=100)


class RuntimeSignal(Signal):
    score: int | None = Field(ge=0, le=100)
    detail: dict
    inference_ms: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)


class Assessment(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    action: Literal['ALLOW', 'REVIEW', 'BLOCK']
    risk_score: int = Field(ge=0, le=100)
    reasons: list[Identifier] = Field(min_length=1, max_length=30)
    detector_signals: list[RuntimeSignal | Signal] = Field(max_length=30)
    model_versions: dict[Identifier, Identifier] = Field(max_length=20)


def blocked(reason):
    return Assessment(action='BLOCK', risk_score=100, reasons=[reason], detector_signals=[], model_versions={})


class Policy(Protocol):
    def ready(self) -> bool: ...
    def precheck(self, request: DecisionRequest, profile: dict) -> bool: ...
    def evaluate(self, request: DecisionRequest, profile: dict) -> list[Signal]: ...
    def decide(self, request: DecisionRequest, profile: dict, signals: list[Signal]) -> Assessment: ...
    def revalidate(self, request: DecisionRequest, profile: dict, signals: list[Signal]) -> Assessment: ...
