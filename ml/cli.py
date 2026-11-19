"""Prepare and evaluate local artifacts for the role A MVP. No model downloads."""

import argparse
import json
import os
import re
from tempfile import TemporaryDirectory
from pathlib import Path

from detection.ports import AllowedEvaluationView
from ml.prompt import ChatMessage, PROMPT_SHA256, analysis_messages
from ml.datasets import labels_target_met, prepare, prepared_split
from ml.evaluation import classification_report, d1_predictions, d1_scores, d1_targets, qwen_report, select_d1_threshold
from ml.experiments import (
    bias_report, comparable_identity, drift_report, qwen_pair_report, read_run, reproducibility_report, resource_report,
)
from ml.records import InputError, encode, read_json, read_jsonl, sha256, write_json


def _prepare(args):
    inputs = {kind: path for kind, path in (("d1", args.d1), ("qwen", args.qwen)) if path is not None}
    audits = {kind: path for kind, path in (("d1", args.d1_label_audit), ("qwen", args.qwen_label_audit)) if path is not None}
    return prepare(inputs, args.sources, args.output, seed=args.seed, assignment_file=args.families, audits=audits)


def _export_sft(args):
    rows, split_sha = prepared_split(args.dataset, "qwen", args.split)
    with TemporaryDirectory(dir=args.output.parent) as directory:
        path = Path(directory) / "messages.jsonl"
        _write_sft_messages(path, rows, args.task, args.profile_version)
        digest = sha256(path)
        os.chmod(path, 0o600)
        os.link(path, args.output)
    return {"output": str(args.output), "rows": len(rows), "split_sha256": split_sha,
            "output_sha256": digest, "prompt_sha256": PROMPT_SHA256}


def _write_sft_messages(path, rows, task, profile_version):
    with path.open("xb") as out:
        for row in rows:
            messages = analysis_messages(AllowedEvaluationView(row.fragments), task, profile_version)
            target = ChatMessage("assistant", encode(row.target).decode("utf-8"))
            out.write(encode({"messages": [msg.to_wire() for msg in (*messages, target)]}) + b"\n")


def _dataset_targets(dataset: Path, kind: str) -> bool:
    manifest = read_json(dataset / "manifest.json")
    info = manifest["datasets"][kind]
    return labels_target_met(info) and all(
        split["target_met"] is True for split in info["splits"].values()
    )


def _export_sft_job(args):
    if re.fullmatch(r"[0-9a-f]{40}", args.model_revision) is None:
        raise InputError("pin the Qwen model to a full Hugging Face revision SHA")
    try:
        eligible = _dataset_targets(args.dataset, "qwen")
    except (KeyError, TypeError) as exc:
        raise InputError("invalid Qwen dataset manifest") from exc
    if not eligible and not args.pilot:
        raise InputError("Qwen composition or label verification targets are still open")
    train, train_sha = prepared_split(args.dataset, "qwen", "train")
    validation, validation_sha = prepared_split(args.dataset, "qwen", "validation")
    # Verify the frozen test file without serializing its contents into the training bundle.
    source_manifest = args.dataset / "manifest.json"
    info = read_json(source_manifest)["datasets"]["qwen"]
    test_sha = info["splits"]["test"]["sha256"]
    if sha256(args.dataset / "qwen-test.jsonl") != test_sha or len({train_sha, validation_sha, test_sha}) != 3:
        raise InputError("Qwen test checksum mismatch or shared split content")
    report = {
        "format": "spl-qwen-lora-v1", "scope": "PILOT" if args.pilot else "QUALIFIED_DATA",
        "targets_met": eligible and not args.pilot,
        "label_verification": {"independent": info["annotation"], "method_audit": info.get("method_audit")},
        "model_id": "Qwen/Qwen3.5-4B", "model_revision": args.model_revision,
        "dataset_manifest_sha256": sha256(source_manifest), "held_out_test_sha256": test_sha,
        "prompt_sha256": PROMPT_SHA256, "task": args.task, "profile_version": args.profile_version,
        "training": {"precision": "bf16", "thinking": False, "rank": 16, "seed": args.seed,
                     "max_input_tokens": 1024, "max_output_tokens": 128},
        "splits": {},
    }
    args.output.mkdir(mode=0o700)
    for name, rows, digest in (("train", train, train_sha), ("validation", validation, validation_sha)):
        path = args.output / f"{name}.jsonl"
        _write_sft_messages(path, rows, args.task, args.profile_version)
        os.chmod(path, 0o600)
        report["splits"][name] = {"rows": len(rows), "split_sha256": digest, "messages_sha256": sha256(path)}
    write_json(args.output / "job.json", report)
    return report


def _calibrate(args):
    rows, split_sha = prepared_split(args.dataset, "d1", "validation")
    run = read_run(args.run, split_sha, qwen=False)
    threshold, metrics = select_d1_threshold(rows, d1_scores(rows, read_jsonl(args.predictions)))
    return {
        "selected_on": "validation", "threshold": threshold, "validation_sha256": split_sha,
        "dataset_manifest_sha256": sha256(args.dataset / "manifest.json"),
        "validation_predictions_sha256": sha256(args.predictions),
        "model": comparable_identity(run, "split_sha256"), "metrics": metrics,
        "validation_targets_met": d1_targets(metrics),
    }


def _d1_test(args):
    rows, split_sha = prepared_split(args.dataset, "d1", "test")
    run = read_run(args.run, split_sha, qwen=False)
    frozen = read_json(args.threshold)
    _, validation_sha = prepared_split(args.dataset, "d1", "validation")
    if (
        not isinstance(frozen, dict) or frozen.get("selected_on") != "validation"
        or frozen.get("validation_sha256") != validation_sha or validation_sha == split_sha
        or frozen.get("dataset_manifest_sha256") != sha256(args.dataset / "manifest.json")
        or frozen.get("model") != comparable_identity(run, "split_sha256")
    ):
        raise InputError("threshold must be frozen on this dataset's validation split and on the same model")
    threshold = frozen.get("threshold")
    predictions = d1_predictions(d1_scores(rows, read_jsonl(args.predictions)), threshold)
    metrics = classification_report(rows, predictions)
    dataset_ready = _dataset_targets(args.dataset, "d1")
    return {
        "run": run, "threshold": threshold, "metrics": metrics,
        "dataset_manifest_sha256": sha256(args.dataset / "manifest.json"),
        "threshold_artifact_sha256": sha256(args.threshold), "predictions_sha256": sha256(args.predictions),
        "dataset_targets_met": dataset_ready, "targets_met": dataset_ready and d1_targets(metrics["overall"]),
    }


def _qwen_compare(args):
    rows, split_sha = prepared_split(args.dataset, "qwen", "test")
    base = read_run(args.base_run, split_sha, qwen=True)
    adapter = read_run(args.adapter_run, split_sha, qwen=True)
    sample = read_json(args.evidence_sample)
    if (not isinstance(sample, list) or not all(isinstance(id_, str) for id_ in sample)
            or len(set(sample)) != len(sample)):
        raise InputError("evidence sample must list distinct gold IDs")
    ids = frozenset(sample)
    reports = [
        qwen_report(rows, read_jsonl(predictions), deadline_ms=run["settings"]["deadline_ms"],
                    evidence_ids=ids, evidence_review=read_json(review))
        for run, predictions, review in (
            (base, args.base_predictions, args.base_evidence),
            (adapter, args.adapter_predictions, args.adapter_evidence),
        )
    ]
    comparison = qwen_pair_report(base, adapter, *reports)
    dataset_ready = _dataset_targets(args.dataset, "qwen")
    return {
        "base_run": base, "adapter_run": adapter, "comparison": comparison,
        "dataset_manifest_sha256": sha256(args.dataset / "manifest.json"),
        "dataset_targets_met": dataset_ready, "targets_met": dataset_ready and comparison["targets_met"],
        "evidence_sample_sha256": sha256(args.evidence_sample),
        "base_evidence_sha256": sha256(args.base_evidence), "adapter_evidence_sha256": sha256(args.adapter_evidence),
        "base_predictions_sha256": sha256(args.base_predictions), "adapter_predictions_sha256": sha256(args.adapter_predictions),
    }


def _bias(args):
    report = bias_report(read_jsonl(args.observations), read_json(args.policy), target=args.target)
    return {"target": args.target, "policy_sha256": sha256(args.policy), **report}


def _drift(args):
    return drift_report(read_json(args.reference), read_json(args.current), threshold=args.threshold)


def _resource(args):
    return resource_report({"fast": read_jsonl(args.fast), "qwen": read_jsonl(args.qwen)},
                           warmup_seconds=args.warmup_seconds, concurrency=args.concurrency)


def _repro(args):
    return reproducibility_report(read_json(args.first), read_json(args.second), target=args.target)


def _paths(parser, *names):
    for name in names:
        parser.add_argument("--" + name, type=Path, required=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    dataset = commands.add_parser("prepare", help="validate, normalize, deduplicate and split local data")
    dataset.set_defaults(handler=_prepare, directory_output=True)
    _paths(dataset, "sources", "output")
    dataset.add_argument("--d1", type=Path)
    dataset.add_argument("--qwen", type=Path)
    dataset.add_argument("--d1-label-audit", type=Path)
    dataset.add_argument("--qwen-label-audit", type=Path)
    dataset.add_argument("--families", type=Path)
    dataset.add_argument("--seed", type=int, required=True)

    export = commands.add_parser("qwen-export-sft", help="export prepared train or validation chat messages")
    _paths(export, "dataset", "output")
    export.add_argument("--split", choices=("train", "validation"), required=True)
    export.add_argument("--task", required=True, help="trusted task reference used at inference")
    export.add_argument("--profile-version", required=True)
    export.set_defaults(handler=_export_sft, writes_messages=True)

    job = commands.add_parser("qwen-export-job", help="freeze the Qwen training inputs without exporting test")
    _paths(job, "dataset", "output")
    job.add_argument("--task", required=True)
    job.add_argument("--profile-version", required=True)
    job.add_argument("--model-revision", required=True)
    job.add_argument("--seed", type=int, default=17)
    job.add_argument("--pilot", action="store_true")
    job.set_defaults(handler=_export_sft_job, directory_output=True)

    calibrate = commands.add_parser("d1-calibrate", help="freeze the rank threshold on validation")
    _paths(calibrate, "dataset", "run", "predictions", "output")
    calibrate.set_defaults(handler=_calibrate)
    test = commands.add_parser("d1-test", help="evaluate the frozen D1 candidate on test")
    _paths(test, "dataset", "run", "predictions", "threshold", "output")
    test.set_defaults(handler=_d1_test)
    qwen = commands.add_parser("qwen-compare", help="compare base and SFT Qwen on the same test split")
    _paths(qwen, "dataset", "base-run", "adapter-run", "base-predictions", "adapter-predictions", "evidence-sample",
           "base-evidence", "adapter-evidence", "output")
    qwen.set_defaults(handler=_qwen_compare)

    bias = commands.add_parser("bias", help="report predeclared group metrics on minimized observations")
    bias.add_argument("--target", choices=("d1", "qwen", "spl"), required=True)
    _paths(bias, "observations", "policy", "output")
    bias.set_defaults(handler=_bias)
    drift = commands.add_parser("drift", help="compare aggregate histograms via total variation")
    _paths(drift, "reference", "current", "output")
    drift.add_argument("--threshold", type=float, required=True)
    drift.set_defaults(handler=_drift)
    resources = commands.add_parser("resources", help="summarize fast-path and Qwen timing/resource runs")
    _paths(resources, "fast", "qwen", "output")
    resources.add_argument("--warmup-seconds", type=int, required=True)
    resources.add_argument("--concurrency", type=int, required=True)
    resources.set_defaults(handler=_resource)
    repro = commands.add_parser("repro", help="compare two independent training runs on the same test")
    _paths(repro, "first", "second", "output")
    repro.add_argument("--target", choices=("d1", "qwen"), required=True)
    repro.set_defaults(handler=_repro)

    args = parser.parse_args(argv)
    try:
        report = args.handler(args)
        if getattr(args, "writes_messages", False):
            print(json.dumps(report, ensure_ascii=False))
            return 0
        if not getattr(args, "directory_output", False):
            write_json(args.output, report)
    except InputError as exc:
        parser.exit(2, f"Invalid artifact: {exc}\n")
    except OSError as exc:
        parser.exit(2, f"File error: {exc.strerror or type(exc).__name__}\n")
    print(json.dumps({"output": str(args.output), "targets_met": report.get("targets_met")},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
