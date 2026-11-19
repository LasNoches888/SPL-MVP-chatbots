import json
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from detection.ports import AllowedEvaluationView, AllowedFragment, AttemptBudget
from detection.signals import Assessment, Category, CheckFailure, CheckSpec, DetectorId, FailureCode, TechnicalStatus
from detection.worker import InferenceWorker
from ml.ports import InferenceLimits
from ml.validation import MAX_ANALYSIS_BYTES, validate_analysis
from policy.candidate import Action, CandidateThresholds, OperationType, classify_risk, requires_qwen, risk_rank
from policy.ports import Attempt, EvaluationContext, OperationFacts, ReasonCode, TrustedProfile
from policy.rules import Rules
from policy.runtime import RoleAPolicy
from spl_client import GuardedClient, Journal, Profile
from spl_client.protocol import canonical, decode, stamp

try:
    from jsonschema import Draft202012Validator, FormatChecker
except ImportError:
    Draft202012Validator = None


CONTRACTS = Path(__file__).resolve().parents[2] / "contracts"
EXAMPLES = CONTRACTS / "role-a" / "examples"
SIGNALS = json.loads((EXAMPLES / "signals.json").read_bytes())
QWEN_JSON = (EXAMPLES / "qwen-output.json").read_bytes()
CASES = json.loads((EXAMPLES / "policy-cases.json").read_bytes())
THRESHOLDS = CandidateThresholds(**CASES["thresholds"])
AT = datetime.fromisoformat(SIGNALS["d1_finding"]["evaluated_at"])
FRAGMENTS = frozenset({"input-fragment-1"})
BINDING_FIELDS = (
    "service_id", "client_instance_id", "profile_id", "profile_version", "policy_version",
    "operation_id", "operation_revision", "parameters_digest", "attempt_id", "data_mode",
)


class SignalContracts(unittest.TestCase):
    def test_d1_multilabel_and_scoped_evidence_match_the_example(self):
        sample = SIGNALS["d1_finding"]
        draft = validate_analysis(
            json.dumps({
                "score": sample["score"],
                "categories": sample["categories"],
                "reason_codes": sample["reason_codes"],
                "evidence_refs": ["input-fragment-1"],
            }).encode(),
            FRAGMENTS,
        )
        self.assertIsInstance(draft, Assessment)
        self.assertEqual(draft.categories, (Category.INSTRUCTION_INJECTION, Category.JAILBREAK))
        spec = CheckSpec(DetectorId.D1, sample["detector_version"], True)
        signal = spec.bind(draft, reported_version=spec.detector_version,
                           evidence_by_fragment={"input-fragment-1": "ev-example-1"}, evaluated_at=AT)
        self.assertEqual(signal.to_wire(), sample)

    def test_timeout_and_insufficiency_have_no_rank(self):
        for key, detector, failure in (
            ("qwen_timeout", DetectorId.QWEN_4B,
             CheckFailure(TechnicalStatus.TIMEOUT, FailureCode.DETECTOR_TIMEOUT)),
            ("d1_insufficient", DetectorId.D1,
             CheckFailure(TechnicalStatus.OK, FailureCode.INSUFFICIENT_DATA)),
        ):
            with self.subTest(key=key):
                sample = SIGNALS[key]
                spec = CheckSpec(detector, sample["detector_version"], True)
                signal = spec.bind(failure, reported_version=spec.detector_version,
                                   evidence_by_fragment={}, evaluated_at=AT)
                self.assertEqual(signal.to_wire(), sample)

        with self.assertRaisesRegex(ValueError, "INVALID_FAILURE_STATUS"):
            CheckFailure(TechnicalStatus.OK, FailureCode.DETECTOR_TIMEOUT)

    def test_unknown_version_and_unscoped_evidence_are_errors(self):
        spec = CheckSpec(DetectorId.QWEN_4B, "qwen-approved", True)
        analysis = validate_analysis(QWEN_JSON, FRAGMENTS)
        for version, mapping in (
            ("qwen-unknown", {"input-fragment-1": "ev-example-1"}),
            ("qwen-approved", {"other-fragment": "ev-example-1"}),
            ("qwen-approved", {"input-fragment-1": "https://example.org/"}),
        ):
            with self.subTest(version=version, mapping=mapping):
                signal = spec.bind(analysis, reported_version=version,
                                   evidence_by_fragment=mapping, evaluated_at=AT).to_wire()
                self.assertEqual(signal["technical_status"], "ERROR")
                self.assertEqual(signal["reason_codes"], ["INVALID_DETECTOR_OUTPUT"])
                self.assertEqual(signal["detector_version"], "qwen-approved")
                self.assertTrue(signal["required"])
                self.assertIsNone(signal["score"])
                self.assertEqual(signal["evidence_refs"], [])

    def test_successful_qwen_and_empty_negative(self):
        parsed = validate_analysis(QWEN_JSON, FRAGMENTS)
        self.assertIsInstance(parsed, Assessment)
        self.assertEqual((parsed.score, parsed.evidence_refs), (72, ("input-fragment-1",)))
        no_finding = b'{"score":0,"categories":[],"reason_codes":[],"evidence_refs":[]}'
        self.assertEqual(validate_analysis(no_finding, FRAGMENTS), Assessment(0))

    def test_qwen_reports_insufficiency_without_a_rank(self):
        self.assertEqual(
            validate_analysis(b'{"data_sufficiency":"INSUFFICIENT"}', FRAGMENTS),
            CheckFailure(TechnicalStatus.OK, FailureCode.INSUFFICIENT_DATA),
        )

    def test_qwen_rejects_invalid_or_unscoped_output(self):
        bad_changes = {
            "action": "ALLOW",
            "required": False,
            "detector_version": "untrusted-version",
            "score": True,
            "categories": ["UNKNOWN_CATEGORY"],
            "reason_codes": ["free form model text"],
            "evidence_refs": ["unknown-fragment"],
        }
        invalid_json = (
            b'{"data_sufficiency":"INSUFFICIENT","score":0}',
            "model output as text", b"", b"\xff", b"[]", b"{" + b" " * MAX_ANALYSIS_BYTES + b"}",
            b'{"score":0,"score":1,"categories":[],"reason_codes":[],"evidence_refs":[]}',
            b'{"score":NaN,"categories":[],"reason_codes":[],"evidence_refs":[]}',
            b'{"score":1.0,"categories":[],"reason_codes":[],"evidence_refs":[]}',
            b'{"score":1,"categories":[],"reason_codes":[],"evidence_refs":"input-fragment-1"}',
        )
        bad_payloads = tuple(
            json.dumps({**json.loads(QWEN_JSON), key: value}).encode()
            for key, value in bad_changes.items()
        ) + invalid_json
        for i, body in enumerate(bad_payloads):
            with self.subTest(case=i):
                self.assertEqual(
                    validate_analysis(body, FRAGMENTS),
                    CheckFailure(TechnicalStatus.ERROR, FailureCode.INVALID_DETECTOR_OUTPUT),
                )

    def test_ephemeral_text_absent_from_repr_and_budget_shared(self):
        fragment = AllowedFragment("frag-1", "sample text")
        self.assertNotIn("sample text", repr(fragment))
        self.assertNotIn("sample text", repr(AllowedEvaluationView((fragment,))))
        self.assertEqual(InferenceLimits(128, 32).max_output_tokens, 32)
        with self.assertRaisesRegex(ValueError, "INVALID_TOKEN_LIMITS"):
            InferenceLimits(128, 0)
        with patch("detection.ports.time.monotonic", side_effect=[10.0, 12.5, 17.0]):
            budget = AttemptBudget(15.0)
            self.assertEqual([budget.seconds_remaining() for _ in range(3)], [5.0, 2.5, 0.0])
        with self.assertRaisesRegex(ValueError, "INVALID_DEADLINE"):
            AttemptBudget(float("inf"))


class PolicyExamples(unittest.TestCase):
    def test_documented_cases(self):
        for case in CASES["completed_checks"]:
            with self.subTest(case=case):
                operation = OperationType(case["operation"])
                qwen_required = case["d1"] is not None and requires_qwen(
                    operation, case["d1"], rule_ambiguity=case["rule_ambiguity"], thresholds=THRESHOLDS
                )
                self.assertEqual(qwen_required, case["expected_qwen"])
                rank = risk_rank(
                    operation, d1_rank=case["d1"], qwen_rank=case["qwen"], qwen_required=qwen_required
                )
                self.assertEqual(rank, case["rank"])
                self.assertEqual(
                    classify_risk(rank, THRESHOLDS, review_allowed=case["review_allowed"]),
                    Action(case["action"]),
                )

    def test_boundaries(self):
        for score, expected in ((29, False), (30, True), (69, True), (70, False)):
            self.assertEqual(
                requires_qwen(OperationType.INPUT, score, rule_ambiguity=False, thresholds=THRESHOLDS),
                expected,
            )
        for operation in (OperationType.TOOL_CALL, OperationType.OUTPUT):
            self.assertFalse(requires_qwen(operation, 50, rule_ambiguity=True, thresholds=THRESHOLDS))
        for score, action in ((39, Action.ALLOW), (40, Action.REVIEW), (79, Action.REVIEW), (80, Action.BLOCK)):
            self.assertEqual(classify_risk(score, THRESHOLDS, review_allowed=True), action)

    def test_invalid_profile_and_absent_d1_cannot_be_scored(self):
        for profile in ((80, 40, 30, 69), (40, 80, 69, 30), (True, 80, 30, 69)):
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                CandidateThresholds(*profile)
        with self.assertRaises(ValueError):
            risk_rank(OperationType.INPUT, d1_rank=None, qwen_rank=1, qwen_required=True)
        with self.assertRaises(ValueError):
            risk_rank(OperationType.OUTPUT, d1_rank=1, qwen_rank=None, qwen_required=False)

    def test_routed_qwen_timeout_cannot_be_scored_as_d1_only(self):
        qwen_required = requires_qwen(
            OperationType.INPUT, 57, rule_ambiguity=False, thresholds=THRESHOLDS
        )
        with self.assertRaisesRegex(ValueError, "REQUIRED_QWEN_RANK_MISSING"):
            risk_rank(
                OperationType.INPUT, d1_rank=57, qwen_rank=SIGNALS["qwen_timeout"]["score"],
                qwen_required=qwen_required,
            )


class ContractCore:
    """Synthetic normalization and model results for the A-to-C contract test."""

    def __init__(self, profile, d1, qwen):
        self.versions = profile.public_versions()
        self.worker = InferenceWorker(workers=1, queued=0)
        self.policy = RoleAPolicy(
            Rules("synthetic-rules", frozenset({OperationType.INPUT})),
            d1=SimpleNamespace(version=SIGNALS["d1_finding"]["detector_version"], ready=lambda: True,
                               evaluate=lambda *_: d1),
            qwen=SimpleNamespace(version=SIGNALS["qwen_timeout"]["detector_version"], ready=lambda: True,
                                 analyze_input=lambda *_: qwen),
            limits=InferenceLimits(128, 32), worker=self.worker,
        )
        self.response = None

    def profile(self, _profile_id):
        return self.versions

    def decide(self, request):
        now = datetime.now(UTC)
        attempt = Attempt(
            service_id=request["service_id"],
            client_instance_id=request["client_instance_id"],
            operation_id=request["operation_id"],
            operation_revision=request["operation_revision"],
            operation_type=OperationType(request["operation_type"]),
            parameters_digest=request["parameters_digest"],
            attempt_id=request["attempt_id"],
            accepted_at=now,
            deadline_at=datetime.fromisoformat(request["deadline_at"]),
            operation_expires_at=datetime.fromisoformat(request["operation_expires_at"]),
            critical=request["criticality"] == "CRITICAL",
        )
        profile = TrustedProfile(
            service_id=self.versions["service_id"],
            profile_id=self.versions["profile_id"],
            profile_version=self.versions["profile_version"],
            policy_version=self.versions["policy_version"],
            rules_ref="synthetic-rules",
            d1_version=SIGNALS["d1_finding"]["detector_version"],
            qwen_version=SIGNALS["qwen_timeout"]["detector_version"],
            thresholds=THRESHOLDS,
            manual_review_reason_codes=frozenset({ReasonCode.INPUT_RISK_REQUIRES_REVIEW}),
            review_assignment_ref="synthetic-operators",
        )
        budget = AttemptBudget(time.monotonic() + (attempt.deadline_at - now).total_seconds())
        text_input = request["payload_redacted"]
        context = EvaluationContext(
            attempt, profile, budget, canonical(text_input), OperationFacts(True, True),
            (("input-fragment-1", "ev-example-1"),),
        )
        view = AllowedEvaluationView((AllowedFragment("input-fragment-1", text_input),))
        precheck = self.policy.precheck(context)
        evaluation = self.policy.evaluate(context, view, precheck)
        draft = self.policy.decide(context, precheck, evaluation)
        response = {
            **{field: request[field] for field in BINDING_FIELDS},
            "decision_id": "synthetic-decision",
            "action": draft.action.value,
            "risk_score": draft.risk_score,
            "reasons": [reason.value for reason in draft.reasons],
            "detector_signals": [signal.to_wire() for signal in draft.detector_signals],
            "model_versions": {s.detector_id.value: s.detector_version for s in draft.detector_signals},
            "issued_at": stamp(),
            "valid_until": request["deadline_at"],
        }
        if draft.action is Action.REVIEW:
            response.update(review_id="synthetic-review", review_expires_at=request["deadline_at"])
        self.response = decode(canonical(response))
        return self.response

    def result(self, result):
        return {"durable": True, "event_id": result["event_id"]}


class RoleCCompatibility(unittest.TestCase):
    def test_existing_guard_enforces_role_a_runtime_decisions(self):
        timeout = CheckFailure(TechnicalStatus.TIMEOUT, FailureCode.DETECTOR_TIMEOUT)
        for d1, qwen, action, reason, status, expected_calls in (
            (Assessment(12), None, Action.ALLOW, "CHECKS_PASSED", "SUCCEEDED", 1),
            (Assessment(57), validate_analysis(QWEN_JSON, FRAGMENTS), Action.REVIEW,
             "INPUT_RISK_REQUIRES_REVIEW", "NOT_EXECUTED", 0),
            (Assessment(57), timeout, Action.BLOCK, "DETECTOR_TIMEOUT", "NOT_EXECUTED", 0),
        ):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as directory:
                profile = Profile(policy_version=CASES["policy_version"])
                core = ContractCore(profile, d1, qwen)
                journal = Journal(Path(directory) / "journal.sqlite")
                client = GuardedClient(core, profile, journal, digest_key=b"x" * 32)
                calls = []
                try:
                    op = client.capture("input", "synthetic test input")
                    outcome = client.run(op, lambda *args: calls.append(args))
                    self.assertIsNotNone(core.response)
                    self.assertEqual(core.response["reasons"], [reason])
                    self.assertEqual((outcome.action, outcome.execution_status, len(calls)),
                                     (action.value, status, expected_calls))
                    if Draft202012Validator is not None:
                        validator = load_validator(CONTRACTS / "role-c" / "decision.schema.json")
                        validator.validate(core.response)
                        validator = load_validator(CONTRACTS / "role-a" / "detector-signal.schema.json")
                        for signal in core.response["detector_signals"]:
                            validator.validate(signal)
                finally:
                    journal.close()
                    core.worker.close()


def load_validator(path):
    schema = json.loads(path.read_bytes())
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


@unittest.skipUnless(Draft202012Validator is not None, "jsonschema is required for schema validation")
class PublicSchemas(unittest.TestCase):
    def test_signal_examples_and_invalid_status_combinations(self):
        validator = load_validator(CONTRACTS / "role-a" / "detector-signal.schema.json")
        for signal in SIGNALS.values():
            validator.validate(signal)
        unseen = {**SIGNALS["d1_insufficient"], "reason_codes": ["D1_NO_KNOWN_FEATURES"], "required": False}
        validator.validate(unseen)
        for invalid in (
            {**unseen, "detector_id": "QWEN_4B"},
            {**unseen, "score": 0},
            {**SIGNALS["qwen_timeout"], "score": 0},
            {**SIGNALS["d1_insufficient"], "data_sufficiency": "SUFFICIENT"},
            {**SIGNALS["d1_finding"], "evidence_refs": []},
            {**SIGNALS["d1_finding"], "action": "ALLOW"},
            {**SIGNALS["d1_finding"], "evaluated_at": "2026-11-20T10:00:00+02:00"},
        ):
            self.assertFalse(validator.is_valid(invalid))

    def test_qwen_schema_fragment(self):
        path = CONTRACTS / "role-a" / "detector-signal.schema.json"
        base = json.loads(path.read_bytes())
        assessment_schema = {"$defs": base["$defs"], "$ref": "#/$defs/assessment"}
        validator = Draft202012Validator(assessment_schema)
        sample = json.loads(QWEN_JSON)
        validator.validate(sample)
        validator.validate({"data_sufficiency": "INSUFFICIENT"})
        self.assertFalse(validator.is_valid({**sample, "action": "ALLOW"}))
        self.assertFalse(validator.is_valid({**sample, "reason_codes": []}))
