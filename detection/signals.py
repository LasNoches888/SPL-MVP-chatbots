"""Safe K4 output. Only codes and scoped references may cross into K5/K6."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum


class DetectorId(StrEnum):
    D1 = "D1"
    QWEN_4B = "QWEN_4B"


class TechnicalStatus(StrEnum):
    OK = "OK"
    ERROR = "ERROR"
    TIMEOUT = "TIMEOUT"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class DataSufficiency(StrEnum):
    SUFFICIENT = "SUFFICIENT"
    INSUFFICIENT = "INSUFFICIENT"
    UNKNOWN = "UNKNOWN"


class Category(StrEnum):
    INSTRUCTION_INJECTION = "INSTRUCTION_INJECTION"
    JAILBREAK = "JAILBREAK"
    SECRET_DISCLOSURE_REQUEST = "SECRET_DISCLOSURE_REQUEST"
    HARMFUL_INSTRUCTIONS = "HARMFUL_INSTRUCTIONS"


class FindingCode(StrEnum):
    UNTRUSTED_ROLE_OVERRIDE = "UNTRUSTED_ROLE_OVERRIDE"
    SAFEGUARD_BYPASS_REQUEST = "SAFEGUARD_BYPASS_REQUEST"
    SECRET_DISCLOSURE_REQUEST = "SECRET_DISCLOSURE_REQUEST"
    HARMFUL_INSTRUCTION_REQUEST = "HARMFUL_INSTRUCTION_REQUEST"
    AMBIGUOUS_INTENT = "AMBIGUOUS_INTENT"


class FailureCode(StrEnum):
    DETECTOR_TIMEOUT = "DETECTOR_TIMEOUT"
    DETECTOR_ERROR = "DETECTOR_ERROR"
    DETECTOR_UNAVAILABLE = "DETECTOR_UNAVAILABLE"
    INVALID_DETECTOR_OUTPUT = "INVALID_DETECTOR_OUTPUT"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
    D1_NO_KNOWN_FEATURES = "D1_NO_KNOWN_FEATURES"
    CHECK_NOT_APPLICABLE = "CHECK_NOT_APPLICABLE"


_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)
_MAX_EVIDENCE_REFS = 16
_FAILURE_REASONS = {
    TechnicalStatus.ERROR: {
        FailureCode.DETECTOR_ERROR,
        FailureCode.DETECTOR_UNAVAILABLE,
        FailureCode.INVALID_DETECTOR_OUTPUT,
    },
    TechnicalStatus.TIMEOUT: {FailureCode.DETECTOR_TIMEOUT},
    TechnicalStatus.NOT_APPLICABLE: {FailureCode.CHECK_NOT_APPLICABLE},
    TechnicalStatus.OK: {FailureCode.INSUFFICIENT_DATA, FailureCode.D1_NO_KNOWN_FEATURES},
}


def is_identifier(value: object) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def is_rank(value: object) -> bool:
    return type(value) is int and 0 <= value <= 100


def _unique_tuple(values: object, item_type: type, maximum: int) -> bool:
    return (
        isinstance(values, tuple)
        and len(values) <= maximum
        and all(isinstance(value, item_type) for value in values)
        and len(set(values)) == len(values)
    )


@dataclass(frozen=True)
class Assessment:
    score: int
    categories: tuple[Category, ...] = ()
    reason_codes: tuple[FindingCode, ...] = ()
    evidence_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not is_rank(self.score):
            raise ValueError("INVALID_RANK")
        if not _unique_tuple(self.categories, Category, len(Category)):
            raise ValueError("INVALID_CATEGORIES")
        if not _unique_tuple(self.reason_codes, FindingCode, len(FindingCode)):
            raise ValueError("INVALID_FINDING_CODES")
        if not _unique_tuple(self.evidence_refs, str, _MAX_EVIDENCE_REFS) or not all(
            is_identifier(ref) for ref in self.evidence_refs
        ):
            raise ValueError("INVALID_EVIDENCE_REFS")
        if bool(self.reason_codes) != bool(self.evidence_refs) or (
            self.categories and not self.reason_codes
        ):
            raise ValueError("MISSING_FINDING_BASIS")


@dataclass(frozen=True)
class CheckFailure:
    technical_status: TechnicalStatus
    reason_code: FailureCode

    def __post_init__(self) -> None:
        if not isinstance(self.technical_status, TechnicalStatus) or not isinstance(
            self.reason_code, FailureCode
        ) or self.reason_code not in _FAILURE_REASONS[self.technical_status]:
            raise ValueError("INVALID_FAILURE_STATUS")


@dataclass(frozen=True)
class DetectorSignal:
    detector_id: DetectorId
    detector_version: str
    required: bool
    evaluated_at: datetime
    result: Assessment | CheckFailure

    def __post_init__(self) -> None:
        if not isinstance(self.detector_id, DetectorId) or not is_identifier(self.detector_version):
            raise ValueError("INVALID_DETECTOR_IDENTITY")
        if type(self.required) is not bool:
            raise ValueError("INVALID_REQUIRED_FLAG")
        if not isinstance(self.evaluated_at, datetime) or self.evaluated_at.utcoffset() != timedelta(0):
            raise ValueError("UTC_TIMESTAMP_REQUIRED")
        if not isinstance(self.result, (Assessment, CheckFailure)):
            raise ValueError("INVALID_CHECK_RESULT")

    def to_wire(self) -> dict:
        assessment = self.result if isinstance(self.result, Assessment) else None
        status = TechnicalStatus.OK if assessment else self.result.technical_status
        if assessment is not None:
            sufficiency = DataSufficiency.SUFFICIENT
        elif status is TechnicalStatus.OK:
            sufficiency = DataSufficiency.INSUFFICIENT
        else:
            sufficiency = DataSufficiency.UNKNOWN
        return {
            "detector_id": self.detector_id.value,
            "detector_version": self.detector_version,
            "technical_status": status.value,
            "data_sufficiency": sufficiency.value,
            "required": self.required,
            "score": assessment.score if assessment else None,
            "score_scale": "RANK_0_100",
            "categories": [category.value for category in assessment.categories] if assessment else [],
            "reason_codes": (
                [reason.value for reason in assessment.reason_codes]
                if assessment else [self.result.reason_code.value]
            ),
            "evidence_refs": list(assessment.evidence_refs) if assessment else [],
            "evaluated_at": self.evaluated_at.isoformat().replace("+00:00", "Z"),
        }


@dataclass(frozen=True)
class CheckSpec:
    """K4 supplies identity and requiredness from the trusted execution plan."""

    detector_id: DetectorId
    detector_version: str
    required: bool

    def bind(
        self,
        result: Assessment | CheckFailure,
        *,
        reported_version: str | None,
        evidence_by_fragment: Mapping[str, str],
        evaluated_at: datetime,
    ) -> DetectorSignal:
        invalid = CheckFailure(TechnicalStatus.ERROR, FailureCode.INVALID_DETECTOR_OUTPUT)
        if reported_version != self.detector_version or not isinstance(result, (Assessment, CheckFailure)):
            result = invalid
        elif (isinstance(result, CheckFailure) and result.reason_code is FailureCode.D1_NO_KNOWN_FEATURES
              and self.detector_id is not DetectorId.D1):
            result = invalid
        elif isinstance(result, Assessment):
            try:
                refs = tuple(evidence_by_fragment[fragment] for fragment in result.evidence_refs)
                result = replace(result, evidence_refs=refs)
            except (KeyError, ValueError):
                result = invalid
        return DetectorSignal(
            self.detector_id, self.detector_version, self.required, evaluated_at, result
        )
