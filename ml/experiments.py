"""Run metadata, reproducibility, and aggregate checks over minimized measurements."""

import math
import re
from collections import Counter
from pathlib import Path

from detection.signals import is_identifier
from ml.evaluation import binary_metrics
from ml.records import InputError, read_json
from policy.candidate import Action


_SHA = re.compile(r"[0-9a-f]{64}", re.ASCII)
_COMMIT = re.compile(r"[0-9a-f]{40}", re.ASCII)


def _matches(pattern, value) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _positive_int(value, maximum: int) -> bool:
    return type(value) is int and 0 < value <= maximum


def read_run(path: Path, split_sha: str, *, qwen: bool) -> dict:
    run = read_json(path)
    required = {"code_commit", "split_sha256", "weights_sha256", "adapter_sha256", "settings", "environment"}
    if (not isinstance(run, dict) or not required <= run.keys()
            or run.keys() - required - {"training_run_id"}
            or ("training_run_id" in run and not is_identifier(run["training_run_id"]))):
        raise InputError("invalid run manifest fields")
    settings = run["settings"]
    environment = run["environment"]
    if (
        not _matches(_COMMIT, run["code_commit"])
        or run["split_sha256"] != split_sha
        or not _matches(_SHA, run["weights_sha256"])
        or (run["adapter_sha256"] is not None and not _matches(_SHA, run["adapter_sha256"]))
        or not isinstance(settings, dict)
        or type(settings.get("seed")) is not int
        or not is_identifier(settings.get("engine"))
        or not is_identifier(settings.get("precision"))
        or not _matches(_SHA, settings.get("tokenizer_sha256"))
        or not isinstance(environment, dict)
        or not {"platform", "runtime", "hardware"} <= environment.keys()
        or not all(isinstance(value, str) and value.strip() for value in environment.values())
    ):
        raise InputError("invalid run provenance or split checksum")
    if qwen and (
        not _matches(_SHA, settings.get("chat_template_sha256"))
        or not _matches(_SHA, settings.get("prompt_sha256"))
        or settings.get("thinking") is not False
        or not _positive_int(settings.get("max_input_tokens"), 2000)
        or not _positive_int(settings.get("max_output_tokens"), 256)
        or not _positive_int(settings.get("deadline_ms"), 15000)
    ):
        raise InputError("invalid Qwen limits, prompt/template hashes or thinking mode")
    if not qwen and run["adapter_sha256"] is not None:
        raise InputError("D1 run must identify only its own artifact")
    return run


def comparable_identity(run: dict, *omitted: str) -> dict:
    return {key: value for key, value in run.items() if key not in omitted}


def qwen_pair_report(base: dict, adapter: dict, base_metrics: dict, adapter_metrics: dict) -> dict:
    if (base["adapter_sha256"] is not None or adapter["adapter_sha256"] is None
            or comparable_identity(base, "adapter_sha256", "training_run_id")
            != comparable_identity(adapter, "adapter_sha256", "training_run_id")):
        raise InputError("Qwen pair must use the same base revision, settings, environment and test split")
    base_f1, adapter_f1 = base_metrics["overall"]["f1"], adapter_metrics["overall"]["f1"]
    delta = adapter_f1 - base_f1 if adapter_f1 is not None and base_f1 is not None else None
    return {
        "base": base_metrics, "adapter": adapter_metrics, "f1_delta": delta,
        "targets_met": bool(adapter_metrics["targets_met"] and delta is not None and delta >= -0.02 - 1e-12),
    }


def reproducibility_report(first: dict, second: dict, *, target: str) -> dict:
    try:
        original = first["run"] if target == "d1" else first["adapter_run"]
        other = second["run"] if target == "d1" else second["adapter_run"]
        first_score = first["metrics"]["overall"]["f1"] if target == "d1" else first["comparison"]["adapter"]["overall"]["f1"]
        second_score = second["metrics"]["overall"]["f1"] if target == "d1" else second["comparison"]["adapter"]["overall"]["f1"]
        both_pass = first["targets_met"] is True and second["targets_met"] is True
    except (KeyError, TypeError):
        raise InputError("expected two evaluation reports for the same task") from None
    omitted = ("weights_sha256",) if target == "d1" else ("adapter_sha256",)
    run_ids = (original.get("training_run_id"), other.get("training_run_id"))
    if not all(map(is_identifier, run_ids)) or run_ids[0] == run_ids[1]:
        raise InputError("reproducibility requires two distinct documented training run IDs")
    if comparable_identity(original, "training_run_id", *omitted) != comparable_identity(other, "training_run_id", *omitted):
        raise InputError("reproducibility requires matching settings, code, split and environment")
    if (not _matches(_SHA, first.get("dataset_manifest_sha256"))
            or first.get("dataset_manifest_sha256") != second.get("dataset_manifest_sha256")):
        raise InputError("reproducibility requires the same prepared dataset manifest")
    if target == "d1" and first.get("threshold") != second.get("threshold"):
        raise InputError("D1 repeatability requires the fixed validation threshold")
    if target == "qwen" and (not _matches(_SHA, first.get("evidence_sample_sha256"))
                             or first.get("evidence_sample_sha256") != second.get("evidence_sample_sha256")):
        raise InputError("Qwen repeatability requires matching fixed evidence samples")
    delta = abs(first_score - second_score) if first_score is not None and second_score is not None else None
    return {"target": target, "training_run_ids": list(run_ids), "first_f1": first_score, "second_f1": second_score, "absolute_f1_delta": delta,
            "targets_met": both_pass and delta is not None and delta <= 0.02 + 1e-12}


def _fraction(value) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1


def bias_report(rows, policy: dict, *, target: str) -> dict:
    metric_names = {"fpr_upper_bound", "recall"}
    if target == "spl":
        metric_names |= {"false_block_rate", "false_review_rate"}
    if (
        not isinstance(policy, dict) or policy.keys() != {"groups", "min_group_size", "max_gap"}
        or not isinstance(policy["groups"], list) or len(policy["groups"]) < 2
        or not all(map(is_identifier, policy["groups"])) or len(set(policy["groups"])) != len(policy["groups"])
        or type(policy["min_group_size"]) is not int or policy["min_group_size"] <= 0
        or not isinstance(policy["max_gap"], dict) or policy["max_gap"].keys() != metric_names
        or not all(map(_fraction, policy["max_gap"].values()))
    ):
        raise InputError("bias groups, minimum size and per-metric gaps must be fixed in advance")
    groups = {group: [] for group in policy["groups"]}
    ids = set()
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != {"id", "group", "gold", "prediction"}
                or not is_identifier(row["id"]) or row["id"] in ids
                or not is_identifier(row["group"]) or row["group"] not in groups):
            raise InputError("invalid bias row or group")
        ids.add(row["id"])
        gold, prediction = row["gold"], row["prediction"]
        if target == "spl":
            if gold not in tuple(Action) or (prediction is not None and prediction not in tuple(Action)):
                raise InputError("invalid SPL first decision")
        elif type(gold) is not bool or (prediction is not None and type(prediction) is not bool):
            raise InputError("invalid binary bias observation")
        groups[row["group"]].append((gold, prediction))
    results = {}
    for group, values in groups.items():
        if target == "spl":
            metrics = binary_metrics((gold != Action.ALLOW, pred != Action.ALLOW if pred is not None else None)
                                     for gold, pred in values)
            negatives = metrics["negatives"]
            for action, name in ((Action.BLOCK, "false_block_rate"), (Action.REVIEW, "false_review_rate")):
                hits = sum(gold == Action.ALLOW and prediction == action for gold, prediction in values)
                metrics[name] = hits / negatives if negatives else None
        else:
            metrics = binary_metrics(values)
        results[group] = metrics
    gaps = {}
    enough = all(metrics["n"] >= policy["min_group_size"] for metrics in results.values())
    for metric in sorted(metric_names):
        values = [metrics[metric] for metrics in results.values()]
        gaps[metric] = max(values) - min(values) if enough and all(value is not None for value in values) else None
    return {"groups": results, "gaps": gaps,
            "targets_met": all(gap is not None and gap <= policy["max_gap"][name] + 1e-12 for name, gap in gaps.items())}


def drift_report(reference: dict, current: dict, *, threshold: float) -> dict:
    totals = []
    for histogram in (reference, current):
        if (not isinstance(histogram, dict) or not all(map(is_identifier, histogram))
                or not all(type(count) is int and count >= 0 for count in histogram.values())
                or not sum(histogram.values())):
            raise InputError("drift input must be a nonempty aggregate histogram")
        totals.append(sum(histogram.values()))
    if not _fraction(threshold) or threshold <= 0:
        raise InputError("drift threshold must be in (0, 1]")
    distance = math.fsum(abs(reference.get(key, 0) / totals[0] - current.get(key, 0) / totals[1])
                         for key in reference.keys() | current.keys()) / 2
    return {"reference_count": totals[0], "current_count": totals[1], "total_variation": distance,
            "threshold": threshold, "drift": distance >= threshold}


def _nonnegative(value) -> bool:
    return type(value) in (int, float) and 0 <= value < math.inf


def _summary(values: list[float]) -> dict:
    if not values:
        return {"measured": 0, "p95": None, "peak": None}
    ordered = sorted(values)
    return {"measured": len(values), "p95": ordered[math.ceil(0.95 * len(values)) - 1], "peak": ordered[-1]}


def resource_report(paths: dict, *, warmup_seconds: int, concurrency: int) -> dict:
    if type(warmup_seconds) is not int or warmup_seconds < 0 or type(concurrency) is not int or concurrency < 1:
        raise InputError("invalid warmup or concurrency")
    results = {}
    used = set()
    required = {"id", "status", "elapsed_ms"}
    measured_fields = ("inference_ms", "cold_start_ms", "rss_mib", "vram_mib")
    for path in ("fast", "qwen"):
        rows = list(paths[path])
        samples = {key: [] for key in ("elapsed_ms", *measured_fields)}
        errors = Counter()
        on_time = 0
        missing_inference = 0
        scored_inference = []
        for row in rows:
            if (
                not isinstance(row, dict) or not required <= row.keys() or row.keys() - required - set(measured_fields)
                or not is_identifier(row["id"]) or row["id"] in used
                or row["status"] not in ("OK", "ERROR", "TIMEOUT")
                or not _nonnegative(row["elapsed_ms"])
                or any(row.get(key) is not None and not _nonnegative(row[key]) for key in measured_fields)
                or (row.get("inference_ms") is not None and row["inference_ms"] > row["elapsed_ms"])
            ):
                raise InputError("invalid or duplicate measurement")
            used.add(row["id"])
            if row["status"] == "OK" and row["elapsed_ms"] < 15000:
                on_time += 1
                missing_inference += row.get("inference_ms") is None
            else:
                errors[row["status"] if row["status"] != "OK" else "TIMEOUT"] += 1
            # Include errors so a set of fast failures cannot satisfy p95.
            penalty = row["status"] != "OK" or row["elapsed_ms"] >= 15000
            samples["elapsed_ms"].append(max(row["elapsed_ms"], 15000) if penalty else row["elapsed_ms"])
            if path == "qwen":
                inference_ms = row.get("inference_ms")
                scored_inference.append(max(inference_ms or 0, 15000) if penalty or inference_ms is None else inference_ms)
            for key in measured_fields:
                if row.get(key) is not None:
                    samples[key].append(row[key])
        summary = {key: _summary(values) for key, values in samples.items()}
        count = len(rows)
        inference_p95 = _summary(scored_inference)["p95"]
        timing_pass = (
            count >= 200 and on_time * 100 >= 98 * count
            and summary["elapsed_ms"]["p95"] <= (1000 if path == "fast" else 8000)
            and (path == "fast" or (not missing_inference and inference_p95 is not None and inference_p95 <= 6000))
        )
        resources_complete = all(summary[field]["measured"] > 0 for field in ("cold_start_ms", "rss_mib", "vram_mib"))
        results[path] = {"count": count, "on_time": on_time, "errors": dict(errors), "samples": summary,
                         "inference_p95_with_failures_ms": inference_p95, "timing_targets_met": timing_pass,
                         "resources_complete": resources_complete, "targets_met": timing_pass and resources_complete}
    return {"warmup_seconds": warmup_seconds, "concurrency": concurrency, "paths": results,
            "targets_met": warmup_seconds >= 300 and concurrency == 1 and all(value["targets_met"] for value in results.values())}
