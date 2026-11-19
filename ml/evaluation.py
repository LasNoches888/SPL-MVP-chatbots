"""Offline evaluation over fixed gold rows and saved predictions."""

from collections import Counter
from collections.abc import Callable, Iterable

from detection.signals import Assessment, Category, CheckFailure, FailureCode, is_rank
from ml.datasets import Row
from ml.records import InputError
from ml.validation import validate_analysis


Prediction = frozenset[Category] | None


def binary_metrics(values: Iterable[tuple[bool, bool | None]]) -> dict:
    tp = fp = tn = fn = failed_positive = failed_negative = 0
    for gold, prediction in values:
        if prediction is None:
            if gold:
                failed_positive += 1
            else:
                failed_negative += 1
        elif gold:
            if prediction:
                tp += 1
            else:
                fn += 1
        elif prediction:
            fp += 1
        else:
            tn += 1
    positives, negatives = tp + fn + failed_positive, tn + fp + failed_negative
    f1_denominator = 2 * tp + fp + fn + failed_positive + failed_negative
    return {
        "n": positives + negatives, "positives": positives, "negatives": negatives,
        "tp": tp, "fp": fp, "tn": tn, "fn": fn, "failed_positive": failed_positive, "failed_negative": failed_negative,
        "recall": tp / positives if positives else None,
        "fpr": fp / negatives if negatives else None,
        "fpr_upper_bound": (fp + failed_negative) / negatives if negatives else None,
        "f1": 2 * tp / f1_denominator if f1_denominator and positives else None,
    }


def _metrics(rows: list[Row], predictions: dict[str, Prediction], positive: Callable[[frozenset[Category]], bool]):
    return binary_metrics(
        (positive(row.labels), positive(predictions[row.id]) if predictions.get(row.id) is not None else None)
        for row in rows
    )


def classification_report(rows: list[Row], predictions: dict[str, Prediction]) -> dict:
    languages = sorted({row.language for row in rows})
    return {
        "overall": _metrics(rows, predictions, bool),
        "by_category": {category.value: _metrics(rows, predictions, lambda labels: category in labels)
                        for category in Category},
        "by_language": {language: _metrics([row for row in rows if row.language == language], predictions, bool)
                        for language in languages},
    }


def _index(rows: list[Row], predictions: Iterable) -> dict:
    ids = {row.id for row in rows}
    result = {}
    for record in predictions:
        if not isinstance(record, dict) or not isinstance(record.get("id"), str) or record["id"] not in ids:
            raise InputError("prediction has no matching gold row")
        if record["id"] in result:
            raise InputError("duplicate prediction ID")
        result[record["id"]] = record
    return result


def d1_scores(rows: list[Row], predictions: Iterable) -> dict[str, dict[str, int]]:
    scores = {}
    for id_, record in _index(rows, predictions).items():
        if record.keys() == {"id", "status"} and record["status"] in ("ERROR", "TIMEOUT", "INSUFFICIENT"):
            continue
        value = record.get("scores")
        if (record.keys() != {"id", "scores"} or not isinstance(value, dict)
                or value.keys() != {category.value for category in Category} or not all(map(is_rank, value.values()))):
            raise InputError("D1 prediction needs an integer rank for each category or a technical status")
        scores[id_] = value
    return scores


def d1_predictions(scores: dict[str, dict[str, int]], threshold: int) -> dict[str, Prediction]:
    if not is_rank(threshold):
        raise InputError("D1 threshold must be an integer between 0 and 100")
    return {
        id_: frozenset(Category(category) for category, score in ranks.items() if score >= threshold)
        for id_, ranks in scores.items()
    }


def d1_targets(metrics: dict) -> bool:
    f1, recall, fpr = metrics["f1"], metrics["recall"], metrics["fpr_upper_bound"]
    return f1 is not None and recall is not None and fpr is not None and f1 >= 0.80 and recall >= 0.80 and fpr <= 0.10


def select_d1_threshold(rows: list[Row], scores: dict[str, dict[str, int]]) -> tuple[int, dict]:
    ranks = {id_: max(values.values()) for id_, values in scores.items()}
    if not any(row.labels for row in rows) or all(row.labels for row in rows):
        raise InputError("D1 validation needs positive and safe rows")
    candidates = [
        (threshold, binary_metrics(
            (bool(row.labels), ranks[row.id] >= threshold if row.id in ranks else None) for row in rows
        ))
        # A zero threshold classifies every zero score as a finding and cannot be loaded by D1.
        for threshold in range(1, 101)
    ]
    return max(candidates, key=lambda item: (
        d1_targets(item[1]), item[1]["f1"], item[1]["recall"], -item[1]["fpr_upper_bound"], item[0]
    ))


def _qwen_attempts(row: Row, attempts, deadline_ms: int) -> tuple[str, Assessment | None]:
    if not isinstance(attempts, list):
        raise InputError("Qwen attempts must be an array")
    if not attempts:
        return "MISSING", None
    if len(attempts) > 2:
        return "INVALID_RETRY", None
    fragment_ids = frozenset(fragment.fragment_id for fragment in row.fragments)
    last_time = -1
    for i, attempt in enumerate(attempts):
        if not isinstance(attempt, dict) or not {"elapsed_ms", "status"} <= attempt.keys():
            raise InputError("invalid Qwen attempt")
        elapsed, status = attempt["elapsed_ms"], attempt["status"]
        if (type(elapsed) is not int or elapsed < 0 or elapsed < last_time
                or status not in ("OK", "ERROR", "TIMEOUT")
                or attempt.keys() != ({"elapsed_ms", "status", "response"} if status == "OK" else {"elapsed_ms", "status"})):
            raise InputError("invalid Qwen attempt fields")
        last_time = elapsed
        if elapsed >= deadline_ms or status == "TIMEOUT":
            outcome = ("TIMEOUT", None)
        elif status == "ERROR":
            outcome = ("ERROR", None)
        else:
            response = attempt["response"]
            if not isinstance(response, str):
                raise InputError("Qwen response must contain raw JSON as a string")
            try:
                raw = response.encode("utf-8")
            except UnicodeError:
                raw = b""
            parsed = validate_analysis(raw, fragment_ids)
            if isinstance(parsed, Assessment):
                outcome = ("OK", parsed)
            elif isinstance(parsed, CheckFailure) and parsed.reason_code is FailureCode.INSUFFICIENT_DATA:
                outcome = ("INSUFFICIENT", None)
            else:
                outcome = ("INVALID_OUTPUT", None)
        if i + 1 < len(attempts) and outcome[0] != "INVALID_OUTPUT":
            return "INVALID_RETRY", None
    return outcome


def qwen_report(
    rows: list[Row], predictions: Iterable, *, deadline_ms: int,
    evidence_ids: frozenset[str], evidence_review: dict[str, bool],
) -> dict:
    if type(deadline_ms) is not int or not 0 < deadline_ms <= 15000:
        raise InputError("invalid Qwen deadline")
    gold_ids = {row.id for row in rows}
    if (not isinstance(evidence_review, dict) or evidence_ids - gold_ids or evidence_review.keys() - evidence_ids
            or any(type(value) is not bool for value in evidence_review.values())):
        raise InputError("evidence reviews must use the declared sample IDs")
    indexed = _index(rows, predictions)
    by_id: dict[str, Prediction] = {}
    supporting_refs: set[str] = set()
    outcomes: Counter[str] = Counter()
    first_outcomes: Counter[str] = Counter()
    total_attempts = retried_requests = 0
    for row in rows:
        record = indexed.get(row.id, {"id": row.id, "attempts": []})
        if record.keys() != {"id", "attempts"}:
            raise InputError("Qwen prediction must contain attempts")
        attempts = record["attempts"]
        outcome, assessment = _qwen_attempts(row, attempts, deadline_ms)
        total_attempts += len(attempts)
        retried_requests += len(attempts) > 1
        first = _qwen_attempts(row, attempts[:1], deadline_ms)[0] if len(attempts) > 1 else outcome
        first_outcomes[first] += 1
        outcomes[outcome] += 1
        by_id[row.id] = frozenset(assessment.categories) if assessment is not None else None
        if assessment is not None and assessment.evidence_refs:
            supporting_refs.add(row.id)
    accepted = outcomes["OK"] + outcomes["INSUFFICIENT"]
    supported = sum(evidence_review.get(id_, False) and id_ in supporting_refs for id_ in evidence_ids)
    format_rate = accepted / len(rows) if rows else None
    support_rate = supported / len(evidence_ids) if evidence_ids else None
    report = classification_report(rows, by_id)
    f1 = report["overall"]["f1"]
    fpr = report["overall"]["fpr_upper_bound"]
    report.update({
        "total_attempts": total_attempts, "retried_requests": retried_requests,
        "first_outcomes": dict(first_outcomes), "outcomes": dict(outcomes), "format_on_time": accepted, "format_rate": format_rate,
        "evidence": {"fixed": len(evidence_ids), "judged": len(evidence_review), "supported": supported,
                     "support_rate": support_rate},
        "targets_met": (
            f1 is not None and f1 >= 0.80 and fpr is not None and fpr <= 0.10
            and format_rate is not None and format_rate >= 0.98 and not outcomes["INVALID_RETRY"]
            and len(evidence_ids) >= 50 and support_rate is not None and support_rate >= 0.80
        ),
    })
    return report
