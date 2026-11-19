"""One bounded parse of model JSON; the Qwen adapter owns the bounded retry."""

import json

from detection.signals import Assessment, Category, CheckFailure, FailureCode, FindingCode, TechnicalStatus


MAX_ANALYSIS_BYTES = 4096


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("DUPLICATE_KEY")
    return obj


def _invalid_constant(_value):
    raise ValueError("INVALID_JSON_CONSTANT")


def validate_analysis(raw: bytes, allowed_fragment_ids: frozenset[str]) -> Assessment | CheckFailure:
    """Model evidence_refs are fragment IDs. CheckSpec.bind resolves them to safe evidence IDs."""
    invalid = CheckFailure(TechnicalStatus.ERROR, FailureCode.INVALID_DETECTOR_OUTPUT)
    if not isinstance(raw, bytes) or len(raw) > MAX_ANALYSIS_BYTES:
        return invalid
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                             parse_constant=_invalid_constant)
        if payload == {"data_sufficiency": "INSUFFICIENT"}:
            return CheckFailure(TechnicalStatus.OK, FailureCode.INSUFFICIENT_DATA)
        if not isinstance(payload, dict) or payload.keys() != {
            "score", "categories", "reason_codes", "evidence_refs"
        }:
            return invalid
        if not all(isinstance(payload[key], list) for key in ("categories", "reason_codes", "evidence_refs")):
            return invalid
        assessment = Assessment(
            score=payload["score"],
            categories=tuple(Category(value) for value in payload["categories"]),
            reason_codes=tuple(FindingCode(value) for value in payload["reason_codes"]),
            evidence_refs=tuple(payload["evidence_refs"]),
        )
    except (ValueError, TypeError, RecursionError):
        return invalid
    return assessment if allowed_fragment_ids.issuperset(assessment.evidence_refs) else invalid
