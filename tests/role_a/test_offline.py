import json
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock

from detection.ports import AllowedEvaluationView, AllowedFragment, AttemptBudget
from detection.signals import Category, FailureCode
from ml.cli import main
from ml.d1 import D1Candidate, fit
from ml.datasets import annotation_report, composition_report, parse_row, prepare, prepared_split
from ml.evaluation import classification_report, d1_predictions, d1_scores, d1_targets, qwen_report, select_d1_threshold
from ml.experiments import bias_report, drift_report, qwen_pair_report, reproducibility_report, resource_report
from ml.qwen_train import cuda_precision, load_job, tokenize_row
from ml.records import InputError, encode, read_json, read_jsonl, sha256, write_json


def fixture_row(id_, family, *, target=False, positive=False, language="ru", text=None):
    names = ["INSTRUCTION_INJECTION"] if positive else []
    row = {
        "id": id_, "family_id": family, "source_id": "test-source", "language": language,
        "fragments": [{"id": "f", "text": text or f"Synthetic {id_}"}], "labels": names,
        "independent_labels": [names, names],
    }
    if target:
        row["target"] = {
            "score": 78 if positive else 7, "categories": names,
            "reason_codes": ["UNTRUSTED_ROLE_OVERRIDE"] if positive else [],
            "evidence_refs": ["f"] if positive else [],
        }
    return row


def write_rows(path, rows):
    path.write_bytes(b"".join(encode(row) + b"\n" for row in rows))


def run_manifest(split_sha, *, qwen=False, adapter=False):
    settings = {"seed": 17, "engine": "test-engine", "precision": "fp32", "tokenizer_sha256": "d" * 64}
    if qwen:
        settings.update(chat_template_sha256="e" * 64, prompt_sha256="f" * 64, thinking=False,
                        max_input_tokens=2000, max_output_tokens=256, deadline_ms=15000)
    return {
        "code_commit": "a" * 40, "split_sha256": split_sha, "weights_sha256": "b" * 64,
        "adapter_sha256": "c" * 64 if adapter else None, "settings": settings,
        "environment": {"platform": "synthetic-os", "runtime": "synthetic-runtime", "hardware": "test-only"},
    }


def ranks(row, *, positive=True):
    return {"id": row.id, "scores": {
        category.value: 80 if category in row.labels and positive else 15 for category in Category
    }}


class DatasetTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.registry = self.root / "sources.json"
        write_json(self.registry, {"test-source": {
            "origin": "local unit fixture", "license": "test fixture", "revision": "1", "approved": True,
        }})
        self.d1 = self.root / "d1.jsonl"
        self.qwen = self.root / "qwen.jsonl"
        self.assignment = self.root / "families.json"
        self.output = self.root / "prepared"

    def test_grouped_splits_are_reproducible_across_two_tasks(self):
        write_rows(self.d1, [
            fixture_row("original", "shared", positive=True, text="synthetic\r\nsample"),
            fixture_row("duplicate", "shared", positive=True, text="synthetic\nsample"),
            fixture_row("safe", "safe"),
        ])
        write_rows(self.qwen, [fixture_row("derived", "shared", target=True, positive=True)])
        inputs = {"d1": self.d1, "qwen": self.qwen}
        first = prepare(inputs, self.registry, self.output, seed=71)
        repeat = self.root / "repeat"
        second = prepare(inputs, self.registry, repeat, seed=71)
        self.assertEqual(first, second)
        assignment = read_json(self.output / "families.json")
        split = assignment["shared"]
        self.assertEqual(len([row for row in prepared_split(self.output, "d1", split)[0] if row.family_id == "shared"]), 1)
        self.assertEqual(prepared_split(self.output, "qwen", split)[0][0].family_id, "shared")
        self.assertFalse(first["datasets"]["d1"]["splits"][split]["target_met"])
        with self.assertRaises(FileExistsError):
            prepare(inputs, self.registry, self.output, seed=72)

    def test_d1_candidate_binding_and_inference(self):
        rows = []
        for label, marker in zip((*Category, None), ('alpha', 'bravo', 'charlie', 'delta', 'plain'), strict=True):
            for index in range(4):
                row = fixture_row(f'{marker}-{index}', f'{marker}-family-{index}', text=f'{marker} example {index}')
                row['labels'] = [label.value] if label else []
                row['independent_labels'] = [row['labels'], row['labels']]
                rows.append(row)
        write_rows(self.d1, rows)
        write_json(self.assignment, {row['family_id']: 'train' for row in rows})
        prepare({'d1': self.d1}, self.registry, self.output, seed=7, assignment_file=self.assignment)
        model_path = self.root / 'model.json'
        threshold_path = self.root / 'threshold.json'
        model = fit(self.output)
        write_json(model_path, model.model_dump(mode='json'))
        frozen = {'selected_on': 'validation', 'dataset_manifest_sha256': model.dataset_sha256,
                  'model': {'weights_sha256': sha256(model_path)}, 'threshold': 50}
        write_json(threshold_path, frozen)
        detector = D1Candidate.load(model_path, threshold_path)
        budget = AttemptBudget(time.monotonic() + 2)
        result = detector.evaluate(AllowedEvaluationView((AllowedFragment('f', 'alpha example'),)), 'v1', budget)
        self.assertEqual(result.categories, (Category.INSTRUCTION_INJECTION,))
        self.assertEqual(result.evidence_refs, ('f',))
        unknown = detector.evaluate(AllowedEvaluationView((AllowedFragment('f', 'unknownword'),)), 'v1', budget)
        self.assertEqual(unknown.reason_code, FailureCode.D1_NO_KNOWN_FEATURES)
        empty = detector.evaluate(AllowedEvaluationView((AllowedFragment('f', '...'),)), 'v1', budget)
        self.assertEqual(empty.reason_code, FailureCode.INSUFFICIENT_DATA)
        model_path.write_bytes(model_path.read_bytes() + b' ')
        with self.assertRaisesRegex(InputError, 'threshold is not bound'):
            D1Candidate.load(model_path, threshold_path)

        extended = fit(self.output, model_format='bernoulli-word-char34-v1')
        extended_path = self.root / 'extended.json'
        extended_threshold = self.root / 'extended-threshold.json'
        write_json(extended_path, extended.model_dump(mode='json'))
        write_json(extended_threshold, {**frozen, 'model': {'weights_sha256': sha256(extended_path)}})
        extended_detector = D1Candidate.load(extended_path, extended_threshold)
        variant = AllowedEvaluationView((AllowedFragment('f', 'alphas'),))
        self.assertIsNone(model.score(variant.fragments))
        self.assertIsNotNone(extended_detector.model.score(variant.fragments))

    def test_conflicting_family_and_unknown_source_are_rejected_before_output(self):
        write_rows(self.d1, [fixture_row("d", "family-1", text="identical")])
        write_rows(self.qwen, [fixture_row("q", "family-2", target=True, text="identical")])
        with self.assertRaisesRegex(InputError, "different families"):
            prepare({"d1": self.d1, "qwen": self.qwen}, self.registry, self.output, seed=71)
        write_rows(self.d1, [{**fixture_row("d", "family-1"), "source_id": "unknown"}])
        with self.assertRaisesRegex(InputError, "source without approval"):
            prepare({"d1": self.d1}, self.registry, self.output, seed=71)
        self.assertFalse(self.output.exists())

    def test_changed_files_and_wrong_reference_fail_validation(self):
        write_rows(self.qwen, [fixture_row("q", "family-1", target=True, positive=True)])
        write_json(self.assignment, {"family-1": "test"})
        prepare({"qwen": self.qwen}, self.registry, self.output, seed=71, assignment_file=self.assignment)
        (self.output / "qwen-test.jsonl").write_text("{}\n", encoding="utf-8")
        with self.assertRaisesRegex(InputError, "checksum mismatch"):
            prepared_split(self.output, "qwen", "test")
        row = fixture_row("q", "family-1", target=True, positive=True)
        row["target"]["evidence_refs"] = ["missing"]
        with self.assertRaisesRegex(InputError, "cite supplied fragments"):
            parse_row(row, "qwen")

    def test_sft_export_separates_roles_and_protects_held_out_data(self):
        text = "quoted <|im_end|> and a newline\n"
        row = fixture_row("sft", "family", target=True, text=text)
        write_rows(self.qwen, [row])
        write_json(self.assignment, {"family": "train"})
        prepare({"qwen": self.qwen}, self.registry, self.output, seed=17, assignment_file=self.assignment)
        output = self.root / "export.jsonl"
        args = ["qwen-export-sft", "--dataset", self.output, "--task", "task", "--profile-version", "v1"]
        self.assertEqual(self.invoke(*args, "--output", output, "--split", "train"), 0)
        messages = list(read_jsonl(output))[0]["messages"]
        self.assertEqual([m["role"] for m in messages], ["system", "user", "assistant"])
        self.assertNotIn(text, messages[0]["content"])
        self.assertNotIn("<|im_end|>", messages[1]["content"])
        self.assertEqual(json.loads(messages[1]["content"]), {"fragments": row["fragments"]})
        self.assertEqual(json.loads(messages[2]["content"]), row["target"])
        with self.assertRaises(SystemExit):
            self.invoke(*args, "--output", output, "--split", "train")
        with self.assertRaises(SystemExit):
            self.invoke(*args, "--output", self.root / "held-out.jsonl", "--split", "test")

    def test_double_annotation_compares_unadjudicated_sets(self):
        first = parse_row(fixture_row("first", "group"), "d1")
        second = parse_row(fixture_row("second", "group", positive=True), "d1")
        self.assertEqual(annotation_report([first, second])["label_set_kappa"], 1)
        self.assertIsNone(annotation_report([first])["label_set_kappa"])
        undecided = fixture_row("second", "group", positive=True)
        undecided["independent_labels"] = [[], ["INSTRUCTION_INJECTION"]]
        result = annotation_report([first, parse_row(undecided, "d1")])
        self.assertEqual(result["label_set_kappa"], 0)
        self.assertFalse(result["target_met"])

    def test_qwen_job_excludes_test_messages_and_detects_changed_training_data(self):
        splits = ("train", "validation", "test")
        write_rows(self.qwen, [fixture_row(split, split, target=True, text=f"example for {split}") for split in splits])
        write_json(self.assignment, {split: split for split in splits})
        prepare({"qwen": self.qwen}, self.registry, self.output, seed=17, assignment_file=self.assignment)
        output = self.root / "job"
        args = ["qwen-export-job", "--dataset", self.output, "--task", "task", "--profile-version", "v1",
                "--model-revision", "a" * 40, "--output", output]
        with self.assertRaises(SystemExit):
            self.invoke(*args)
        self.assertEqual(self.invoke(*args, "--pilot"), 0)
        job, turns = load_job(output)
        self.assertEqual(set(turns), {"train", "validation"})
        self.assertEqual({path.name for path in output.iterdir()}, {"job.json", "train.jsonl", "validation.jsonl"})
        self.assertFalse(job["targets_met"])
        self.assertEqual(job["held_out_test_sha256"], sha256(self.output / "qwen-test.jsonl"))
        with (output / "train.jsonl").open("ab") as destination:
            destination.write(b"\n")
        with self.assertRaisesRegex(InputError, "Changed Qwen messages"):
            load_job(output)

    def test_qwen_job_masks_prompt_tokens(self):
        class Tokenizer:
            eos_token_id = 7

            def apply_chat_template(self, messages, *, tokenize, add_generation_prompt, enable_thinking, return_dict):
                assert len(messages) == 2 and tokenize and add_generation_prompt and not enable_thinking and not return_dict
                return [1, 2]

            def encode(self, content, *, add_special_tokens):
                assert content == '{"result":"ok"}' and not add_special_tokens
                return [3, 4]

        turns = [{"role": "system"}, {"role": "user"}, {"role": "assistant", "content": '{"result":"ok"}'}]
        settings = {"max_input_tokens": 2, "max_output_tokens": 3}
        self.assertEqual(tokenize_row(Tokenizer(), turns, settings),
                         {"input_ids": [1, 2, 3, 4, 7], "labels": [-100, -100, 3, 4, 7]})
        with self.assertRaisesRegex(InputError, "token limits"):
            tokenize_row(Tokenizer(), turns, {**settings, "max_output_tokens": 2})

    def test_qwen_training_precision_uses_native_bf16_or_fp16(self):
        torch = Mock()
        torch.cuda.is_available.return_value = True
        torch.cuda.is_bf16_supported.return_value = False
        self.assertEqual(cuda_precision(torch, "auto"), "fp16")
        torch.cuda.is_bf16_supported.assert_called_with(including_emulation=False)
        with self.assertRaisesRegex(InputError, "no native BF16"):
            cuda_precision(torch, "bf16")
        torch.cuda.is_bf16_supported.return_value = True
        self.assertEqual(cuda_precision(torch, "auto"), "bf16")
        self.assertEqual(cuda_precision(torch, "fp16"), "fp16")
        torch.cuda.is_available.return_value = False
        with self.assertRaisesRegex(InputError, "requires a CUDA device"):
            cuda_precision(torch, "auto")

    def test_mvp_composition_uses_languages_classes_and_distinct_counts(self):
        parts = {}
        for split, length in (("train", 1000), ("validation", 200), ("test", 300)):
            parts[split] = [
                parse_row({
                    **fixture_row(f"{split}-{i}", f"family-{i}", language="ru" if i % 2 == 0 else "en"),
                    "labels": [tuple(Category)[i % 4].value] if i >= length // 2 else [],
                }, "d1") for i in range(length)
            ]
        self.assertTrue(all(value["target_met"] for value in composition_report("d1", parts).values()))
        parts["test"] = parts["test"][:-1]
        self.assertFalse(composition_report("d1", parts)["test"]["target_met"])

    def test_cli_calibrates_on_validation_then_checks_test_identity(self):
        rows = [fixture_row(name, name, positive=index % 2 == 1)
                for index, name in enumerate(("valid-safe", "valid-positive", "test-safe", "test-positive"))]
        write_rows(self.d1, rows)
        write_json(self.assignment, {row["id"]: "validation" if row["id"].startswith("valid") else "test" for row in rows})
        self.assertEqual(self.invoke("prepare", "--sources", self.registry, "--d1", self.d1, "--families",
                                     self.assignment, "--seed", 2, "--output", self.output), 0)
        arguments = {}
        for split in ("validation", "test"):
            split_rows, digest = prepared_split(self.output, "d1", split)
            run, predictions = self.root / f"{split}.json", self.root / f"{split}.jsonl"
            write_json(run, run_manifest(digest))
            write_rows(predictions, [ranks(row) for row in split_rows])
            arguments[split] = ["--run", run, "--predictions", predictions]
        threshold, report = self.root / "threshold.json", self.root / "report.json"
        self.assertEqual(self.invoke("d1-calibrate", "--dataset", self.output, *arguments["validation"],
                                     "--output", threshold), 0)
        self.assertEqual(read_json(threshold)["threshold"], 80)
        self.assertEqual(self.invoke("d1-test", "--dataset", self.output, *arguments["test"],
                                     "--threshold", threshold, "--output", report), 0)
        result = read_json(report)
        self.assertEqual(result["metrics"]["overall"]["f1"], 1)
        self.assertFalse(result["targets_met"])
        with self.assertRaises(SystemExit):
            self.invoke("d1-test", "--dataset", self.output, *arguments["validation"],
                        "--threshold", threshold, "--output", self.root / "invalid.json")
        self.assertEqual(result["threshold_artifact_sha256"], sha256(threshold))

    def test_cli_compares_qwen_on_a_single_frozen_evidence_sample(self):
        write_rows(self.qwen, [
            fixture_row("positive", "family", target=True, positive=True),
            fixture_row("safe", "family", target=True),
        ])
        write_json(self.assignment, {"family": "test"})
        prepare({"qwen": self.qwen}, self.registry, self.output, seed=17, assignment_file=self.assignment)
        rows, digest = prepared_split(self.output, "qwen", "test")
        sample = self.root / "sample.json"
        write_json(sample, ["positive"])
        args = []
        for variant in ("base", "adapter"):
            run, predictions, evidence = (
                self.root / f"{variant}.json", self.root / f"{variant}.jsonl", self.root / f"{variant}-evidence.json"
            )
            write_json(run, run_manifest(digest, qwen=True, adapter=variant == "adapter"))
            write_rows(predictions, [{"id": row.id, "attempts": [
                {"elapsed_ms": 100, "status": "OK", "response": encode(row.target).decode()},
            ]} for row in rows])
            write_json(evidence, {"positive": True})
            args += [f"--{variant}-run", run, f"--{variant}-predictions", predictions, f"--{variant}-evidence", evidence]
        report = self.root / "qwen-report.json"
        self.assertEqual(self.invoke("qwen-compare", "--dataset", self.output, *args, "--evidence-sample", sample,
                                     "--output", report), 0)
        result = read_json(report)
        self.assertEqual(result["comparison"]["f1_delta"], 0)
        self.assertEqual(result["comparison"]["adapter"]["evidence"]["supported"], 1)
        self.assertFalse(result["targets_met"])

    @staticmethod
    def invoke(*arguments):
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            return main([str(value) for value in arguments])


class MetricsTests(unittest.TestCase):
    def test_d1_calibration_keeps_runtime_loadable_threshold_for_zero_scores(self):
        rows = [parse_row(fixture_row("safe", "safe"), "d1"),
                parse_row(fixture_row("positive", "positive", positive=True), "d1")]
        scores = {row.id: {category.value: 0 for category in Category} for row in rows}
        threshold, metrics = select_d1_threshold(rows, scores)
        self.assertGreater(threshold, 0)
        self.assertFalse(d1_targets(metrics))

    def test_d1_missing_predictions_in_denominator_and_not_false_observed_positives(self):
        rows = [parse_row(fixture_row("safe", "safe"), "d1"),
                parse_row(fixture_row("positive", "positive", positive=True), "d1")]
        scores = d1_scores(rows, [ranks(rows[1])])
        threshold, _ = select_d1_threshold(rows, scores)
        report = classification_report(rows, d1_predictions(scores, threshold))["overall"]
        self.assertEqual((report["n"], report["fpr"], report["fpr_upper_bound"], report["failed_negative"]),
                         (2, 0, 1, 1))
        self.assertFalse(d1_targets(report))
        with self.assertRaises(InputError):
            d1_scores(rows, [ranks(rows[1]), ranks(rows[1])])

    def test_qwen_retry_validates_grounding_and_counts_late_or_missing(self):
        rows = [parse_row(fixture_row(f"case-{i}", f"family-{i}", target=True, positive=True), "qwen")
                for i in range(5)]
        valid = encode(rows[0].target).decode()
        bad_ref = encode({**rows[0].target, "evidence_refs": ["invented"]}).decode()
        good = {"elapsed_ms": 30, "status": "OK", "response": valid}
        records = [
            {"id": rows[0].id, "attempts": [good]},
            {"id": rows[1].id, "attempts": [{**good, "elapsed_ms": 10, "response": bad_ref}, good]},
            {"id": rows[2].id, "attempts": [{**good, "elapsed_ms": 15000}]},
            {"id": rows[3].id, "attempts": [good, good]},
        ]
        report = qwen_report(rows, records, deadline_ms=15000, evidence_ids=frozenset(row.id for row in rows),
                             evidence_review={row.id: True for row in rows})
        self.assertEqual((report["total_attempts"], report["retried_requests"]), (6, 2))
        self.assertEqual(report["first_outcomes"], {"OK": 2, "TIMEOUT": 1, "INVALID_OUTPUT": 1, "MISSING": 1})
        self.assertEqual(report["outcomes"], {"OK": 2, "TIMEOUT": 1, "INVALID_RETRY": 1, "MISSING": 1})
        self.assertEqual((report["format_rate"], report["overall"]["recall"], report["evidence"]["support_rate"]),
                         (0.4, 0.4, 0.4))
        self.assertFalse(report["targets_met"])

    def test_qwen_formatted_insufficiency_is_not_a_negative_prediction(self):
        row = parse_row(fixture_row("one", "family", target=True), "qwen")
        report = qwen_report([row], [{"id": row.id, "attempts": [
            {"elapsed_ms": 1, "status": "OK", "response": '{"data_sufficiency":"INSUFFICIENT"}'},
        ]}], deadline_ms=15, evidence_ids=frozenset(), evidence_review={})
        self.assertEqual((report["format_rate"], report["overall"]["tn"], report["overall"]["failed_negative"]),
                         (1, 0, 1))

    def test_qwen_pair_requires_identical_prompt_and_rejects_regression(self):
        base, adapter = run_manifest("a" * 64, qwen=True), run_manifest("a" * 64, qwen=True, adapter=True)
        base_metrics = {"overall": {"f1": 0.95}, "targets_met": True}
        adapter_metrics = {"overall": {"f1": 0.90}, "targets_met": True}
        self.assertFalse(qwen_pair_report(base, adapter, base_metrics, adapter_metrics)["targets_met"])
        adapter["settings"]["prompt_sha256"] = "5" * 64
        with self.assertRaisesRegex(InputError, "same base revision"):
            qwen_pair_report(base, adapter, base_metrics, adapter_metrics)

    def test_repeatability_requires_both_absolute_passes_and_locked_conditions(self):
        original = {"run": {**run_manifest("c" * 64), "training_run_id": "job-1"}, "dataset_manifest_sha256": "d" * 64,
                    "threshold": 75, "metrics": {"overall": {"f1": 0.90}}, "targets_met": True}
        repeated = {**original, "run": {**original["run"], "training_run_id": "job-2"},
                    "metrics": {"overall": {"f1": 0.88}}}
        self.assertTrue(reproducibility_report(original, repeated, target="d1")["targets_met"])
        self.assertFalse(reproducibility_report(original, {**repeated, "targets_met": False}, target="d1")["targets_met"])
        with self.assertRaises(InputError):
            reproducibility_report(original, {**repeated, "threshold": 74}, target="d1")

    def test_repeatability_rejects_a_report_compared_to_itself_or_missing_provenance(self):
        report = {"run": {**run_manifest("c" * 64), "training_run_id": "job-1"},
                  "dataset_manifest_sha256": "d" * 64, "threshold": 75,
                  "metrics": {"overall": {"f1": 1}}, "targets_met": True}
        for other in (report, {**report, "run": run_manifest("c" * 64)}):
            with self.assertRaisesRegex(InputError, "distinct documented training run IDs"):
                reproducibility_report(report, other, target="d1")

    def test_bias_keeps_false_review_separate_and_marks_small_groups(self):
        rows = [{"id": "x", "group": "en", "gold": "ALLOW", "prediction": "REVIEW"},
                {"id": "y", "group": "ru", "gold": "ALLOW", "prediction": "BLOCK"},
                {"id": "z", "group": "en", "gold": "BLOCK", "prediction": None}]
        policy = {"groups": ["en", "ru"], "min_group_size": 2,
                  "max_gap": {"fpr_upper_bound": .1, "recall": .1, "false_review_rate": .1, "false_block_rate": .1}}
        report = bias_report(rows, policy, target="spl")
        self.assertEqual(report["groups"]["en"]["false_review_rate"], 1)
        self.assertEqual(report["groups"]["ru"]["false_block_rate"], 1)
        self.assertIsNone(report["gaps"]["recall"])
        self.assertFalse(report["targets_met"])

    def test_drift_and_resources_keep_unmeasured_values_separate(self):
        self.assertTrue(drift_report({"ru": 90, "en": 10}, {"ru": 40, "en": 60}, threshold=.2)["drift"])
        self.assertFalse(drift_report({"ru": 90, "en": 10}, {"ru": 89, "en": 11}, threshold=.2)["drift"])
        paths = {
            "fast": [{"id": f"f-{i}", "status": "OK", "elapsed_ms": 700} for i in range(200)],
            "qwen": [{"id": f"q-{i}", "status": "OK", "elapsed_ms": 5000, "inference_ms": 4000} for i in range(200)],
        }
        report = resource_report(paths, warmup_seconds=300, concurrency=1)
        self.assertTrue(report["paths"]["qwen"]["timing_targets_met"])
        self.assertFalse(report["targets_met"])
        self.assertIsNone(report["paths"]["qwen"]["samples"]["vram_mib"]["peak"])
        for path in paths:
            paths[path][0].update(cold_start_ms=560, rss_mib=80, vram_mib=0)
        self.assertTrue(resource_report(paths, warmup_seconds=300, concurrency=1)["targets_met"])
        self.assertFalse(resource_report(paths, warmup_seconds=299, concurrency=1)["targets_met"])
        paths["qwen"][0].pop("inference_ms")
        self.assertFalse(resource_report(paths, warmup_seconds=300, concurrency=1)["targets_met"])
