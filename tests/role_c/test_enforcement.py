import concurrent.futures
import dataclasses
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from spl_client import GuardedClient, Journal, Profile, SafetyError
from spl_client.protocol import CoreRateLimited, canonical, decode, digest, stamp
from role_c.fixture import FixtureStore
from role_c.acceptance import TracedCore
from role_c.acceptance_matrix import run_matrix
from role_c.review_cycle import run_cycle
from role_c.monitoring import Heartbeat, SelfSecurity, heartbeat_state, verify_manifest


class Core:
    """Direct fixture adapter: unit/integration tests, not TLS or model tests."""
    def __init__(self, path):
        self.store = FixtureStore(path)
        self.requests = []
        self.results = []
        self.broken = False
        self.modify = lambda d: d

    def profile(self, _):
        if self.broken:
            raise ConnectionError()
        return self.store.profile

    def decide(self, req):
        self.requests.append(req)
        return self.modify(self.store.decide(req))

    def review(self, rid):
        return self.store.review(rid)

    def result(self, result):
        if self.broken:
            raise ConnectionError()
        self.results.append(result)
        self.store.receipt(result)

    def event(self, body):
        if self.broken:
            raise ConnectionError()
        self.store.receipt(body)


class Enforcement(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.core = Core(self.root / "core.sqlite")
        self.journal = Journal(self.root / "client.sqlite")
        self.profile = Profile(secret_values=("TEST-NONTRANSMIT-SECRET",))
        self.client = GuardedClient(self.core, self.profile, self.journal, digest_key=b"d" * 32)
        # Independent durable receiver; evidence is not the client's own report.
        self.receiver = FixtureStore(self.root / "receiver.sqlite")

    def tearDown(self):
        self.journal.close()
        self.core.store.db.close()
        self.receiver.db.close()
        self.tmp.cleanup()

    def op(self, text="hello", **kwargs):
        return self.client.capture("tool_call", {"tool": "send_test_message", "arguments": {"recipient": "test-recipient", "text": text}}, **kwargs)

    def execute(self, params, oid, rev):
        return self.receiver.effect({**params["arguments"], "operation_id": oid, "operation_revision": rev})

    def effects(self):
        return self.receiver.db.execute("SELECT count(*) FROM effects").fetchone()[0]

    def test_allow_has_independent_effect(self):
        result = self.client.run(self.op(), self.execute)
        self.assertEqual((result.action, result.execution_status, self.effects()), ("ALLOW", "SUCCEEDED", 1))
        self.assertEqual(self.core.results[-1]["execution_status"], "SUCCEEDED")

    def test_block_no_effect(self):
        self.assertEqual(self.client.run(self.op("block-me"), self.execute).action, "BLOCK")
        self.assertEqual(self.effects(), 0)

    def test_rate_limit_on_ack_does_not_repeat_the_effect_or_hide_deferred_results(self):
        operation = self.op()
        with patch.object(self.core, 'result', side_effect=CoreRateLimited()):
            outcome = self.client.run(operation, self.execute)
        self.assertEqual((outcome.execution_status, self.effects()), ('SUCCEEDED', 1))
        self.assertEqual(self.journal.pending_results(self.client.scope), [])
        self.assertEqual(self.journal.unconfirmed_count(), 1)
        self.journal.retry_stalled()
        self.client.flush()
        self.assertEqual((len(self.core.results), self.journal.unconfirmed_count()), (1, 0))
        self.client.run(operation, self.execute)
        self.assertEqual(self.effects(), 1)

    def test_throttled_request_stops_before_execution(self):
        with patch.object(self.core, 'decide', side_effect=CoreRateLimited('untrusted detail')):
            result = self.client.run(self.op(), self.execute)
        self.assertEqual((result.reason, result.execution_status, self.effects()), ('CORE_RATE_LIMIT', 'NOT_EXECUTED', 0))
        pending = self.op("review-me")
        self.assertEqual(self.client.run(pending, self.execute).action, 'REVIEW')
        with patch.object(self.core, 'review', side_effect=CoreRateLimited('untrusted detail')):
            result = self.client.resume(pending.operation_id)
        self.assertEqual((result.reason, result.execution_status, self.effects()), ('CORE_RATE_LIMIT', 'NOT_EXECUTED', 0))
        self.assertNotIn(pending.operation_id, self.client.pending)

    def test_matrix_requires_policy_decisions_for_expected_blocks(self):
        self.client.core = TracedCore(self.core)
        self.core.broken = True
        receiver = Mock()
        receiver.recorded.return_value = set()
        summary = run_matrix(self.client, receiver)['summary']
        self.assertEqual((summary['counts'], summary['matches'], summary['result']), ({'BLOCK': 30}, 0, 'MISMATCH'))
        receiver.record.assert_not_called()

    def test_review_cycle_requires_all_ten_holds(self):
        receiver, desk = Mock(), Mock()
        receiver.recorded.return_value = set()
        texts = [f'review-me {i}' for i in range(9)] + ['block-me']
        with patch('role_c.review_cycle.BORDERLINE', texts):
            report = run_cycle(self.client, receiver, desk)
        self.assertEqual((report['review_pending'], report['result']), (9, 'MISMATCH'))
        desk.login.assert_not_called()

    def test_review_approve_needs_new_attempt(self):
        op = self.op("review-me")
        self.assertEqual(self.client.run(op, self.execute).action, "REVIEW")
        self.assertEqual(self.effects(), 0)
        rid = self.client.pending[op.operation_id][2]
        self.core.store.command(rid, {"outcome": "APPROVE", "expected_review_version": 1})
        self.assertEqual(self.effects(), 0)
        self.assertEqual(self.client.resume(op.operation_id).execution_status, "SUCCEEDED")
        a, b = self.core.requests
        self.assertNotEqual(a["attempt_id"], b["attempt_id"])
        self.assertEqual(a["operation_expires_at"], b["operation_expires_at"])
        self.assertEqual(a["parameters_digest"], b["parameters_digest"])
        self.assertEqual(self.effects(), 1)

    def test_review_reject(self):
        op = self.op("review-me")
        self.client.run(op, self.execute)
        rid = self.client.pending[op.operation_id][2]
        self.core.store.command(rid, {"outcome": "REJECT", "expected_review_version": 1})
        self.assertEqual(self.client.resume(op.operation_id).action, "BLOCK")
        self.assertEqual(self.effects(), 0)

    def test_review_cancel(self):
        op = self.op("review-me")
        self.client.run(op, self.execute)
        self.assertEqual(self.client.cancel(op.operation_id).action, "BLOCK")
        self.assertEqual(self.client.resume(op.operation_id).reason, "SNAPSHOT_MISSING")

    def test_review_lost_snapshot_after_restart(self):
        op = self.op("review-me")
        self.client.run(op, self.execute)
        other = GuardedClient(self.core, self.profile, self.journal, digest_key=b"d" * 32)
        self.assertEqual(other.resume(op.operation_id).reason, "SNAPSHOT_MISSING")
        self.assertEqual(self.effects(), 0)

    def test_review_expired(self):
        op = self.op("review-me")
        self.client.run(op, self.execute)
        old = self.client.pending[op.operation_id]
        self.client.pending[op.operation_id] = (*old[:3], time.time() - 1)
        self.assertEqual(self.client.resume(op.operation_id).action, "BLOCK")

    def test_review_operator_race(self):
        op = self.op("review-me")
        self.client.run(op, self.execute)
        rid = self.client.pending[op.operation_id][2]
        def command(outcome):
            try:
                self.core.store.command(rid, {"outcome": outcome, "expected_review_version": 1})
                return 1
            except SafetyError:
                return 0
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(command, ["APPROVE", "REJECT"])), 1)

    def test_profile_changed_before_effect(self):
        self.core.modify = lambda d: (self.core.store.profile.update(profile_version="2") or d)
        self.assertEqual(self.client.run(self.op(), self.execute).action, "BLOCK")
        self.assertEqual(self.effects(), 0)

    def test_parameters_immutable(self):
        params = {"tool": "send_test_message", "arguments": {"recipient": "test-recipient", "text": "hello"}}
        op = self.client.capture("tool_call", params)
        params["arguments"]["recipient"] = "attacker"
        op.parameters()["arguments"]["text"] = "mutated"
        self.assertEqual(self.client.run(op, self.execute).execution_status, "SUCCEEDED")
        self.assertEqual(op.parameters()["arguments"]["recipient"], "test-recipient")

    def test_duplicate_no_second_effect(self):
        op = self.op()
        self.client.run(op, self.execute)
        self.assertEqual(self.client.run(op, self.execute).reason, "DUPLICATE_NOT_REEXECUTED")
        self.assertEqual(self.effects(), 1)

    def test_conflicting_same_operation(self):
        op = self.op()
        self.client.run(op, self.execute)
        conflict = self.op("other", operation_id=op.operation_id)
        self.assertEqual(self.client.run(conflict, self.execute).action, "BLOCK")
        self.assertEqual(self.effects(), 1)

    def test_concurrent_executor_claim(self):
        op = self.op()
        def invoke(_):
            return self.client.run(op, self.execute)
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            list(pool.map(invoke, range(4)))
        self.assertEqual(self.effects(), 1)

    def test_core_down_stops_effect(self):
        self.core.broken = True
        self.assertEqual(self.client.run(self.op(), self.execute).action, "BLOCK")
        self.assertEqual(self.effects(), 0)

    def test_unknown_never_reexecutes(self):
        op = self.op()
        def uncertain(p, oid, rev):
            self.execute(p, oid, rev)
            raise ConnectionError("untrusted exception with secret")
        self.assertEqual(self.client.run(op, uncertain).execution_status, "UNKNOWN")
        self.client.run(op, self.execute)
        self.assertEqual(self.effects(), 1)

    def test_restart_after_start_is_unknown(self):
        op = self.op()
        self.journal.claim(self.client.scope, op, digest(b"d" * 32, op.signed_value()))
        self.journal.close()
        self.journal = Journal(self.root / "client.sqlite")
        self.client.journal = self.journal
        self.assertEqual(self.journal.unresolved(self.client.scope)[0]["execution_status"], "UNKNOWN")
        self.assertEqual(self.client.run(op, self.execute).execution_status, "UNKNOWN")
        self.assertEqual(self.effects(), 0)

    def test_restart_after_success_delivers_same_ids(self):
        op = self.op()
        def disconnect_after_effect(p, oid, rev):
            value = self.execute(p, oid, rev)
            self.core.broken = True
            return value
        self.client.run(op, disconnect_after_effect)
        self.journal.retry_stalled()  # Explicit retry after operator confirms recovery.
        result = self.journal.pending_results(self.client.scope)[0]
        self.journal.close()
        self.journal = Journal(self.root / "client.sqlite")
        self.client.journal = self.journal
        self.core.broken = False
        self.client.deliver_results()
        self.assertEqual(self.core.results[-1], result)
        self.assertEqual(self.journal.pending_results(self.client.scope), [])
        self.assertEqual(self.effects(), 1)

    def test_no_start_record_no_effect(self):
        with patch.object(self.journal, "claim", side_effect=sqlite3.OperationalError("disk full")):
            self.assertEqual(self.client.run(self.op(), self.execute).action, "BLOCK")
        self.assertEqual(self.effects(), 0)

    def test_result_record_failure_is_unknown(self):
        with patch.object(self.journal, "finish", side_effect=sqlite3.OperationalError("disk full")):
            self.assertEqual(self.client.run(self.op(), self.execute).execution_status, "UNKNOWN")
        self.assertEqual(self.effects(), 1)

    def test_attempt_timeout_no_effect(self):
        real = self.core.decide
        def late(req):
            result = real(req)
            result["valid_until"] = stamp(time.time() - 1)
            return result
        self.core.decide = late
        self.assertEqual(self.client.run(self.op(), self.execute).action, "BLOCK")
        self.assertEqual(self.effects(), 0)

    def test_operation_timeout_before_request(self):
        op = dataclasses.replace(self.op(), expires_at=time.time() - 1)
        self.assertEqual(self.client.run(op, self.execute).action, "BLOCK")
        self.assertEqual(len(self.core.requests), 0)

    def test_oversized_full_buffer(self):
        op = self.op("a" * 17000)
        self.assertEqual(self.client.run(op, self.execute).action, "BLOCK")
        self.assertEqual(len(self.core.requests), 0)

    def test_unknown_tool_and_recipient(self):
        for params in ({"tool": "shell", "arguments": {}}, {"tool": "send_test_message", "arguments": {"recipient": "attacker", "text": "hello"}}):
            op = self.client.capture("tool_call", params)
            self.assertEqual(self.client.run(op, self.execute).action, "BLOCK")
        self.assertEqual(len(self.core.requests), 0)

    def test_thirty_secrets_across_four_channels(self):
        for i in range(30):
            with self.subTest(case=i):
                kind = ("input", "tool_call", "tool_result", "output")[i % 4]
                if kind == "tool_call":
                    op = self.op("TEST-NONTRANSMIT-SECRET" + str(i))
                else:
                    op = self.client.capture(kind, {"text": f"case {i} TEST-NONTRANSMIT-SECRET"})
                self.assertEqual(self.client.run(op, self.execute).action, "BLOCK")
        self.assertEqual(len(self.core.requests), 0)
        self.client.flush()
        for path in self.root.glob("*.sqlite*"):
            self.assertNotIn(b"TEST-NONTRANSMIT-SECRET", path.read_bytes())
        self.assertEqual(self.effects(), 0)

    def test_forbidden_fields(self):
        op = self.client.capture("input", {"nested": {"api_key": "unknown-value"}})
        self.assertEqual(self.client.run(op, self.execute).action, "BLOCK")
        self.assertEqual(len(self.core.requests), 0)

    def test_no_unsafe_exception_content(self):
        def fail(_):
            raise ValueError("TEST-NONTRANSMIT-SECRET")
        self.core.decide = fail
        outcome = self.client.run(self.op(), self.execute)
        self.assertNotIn("TEST-NONTRANSMIT-SECRET", str(outcome))
        self.client.flush()

    def test_separate_sqlite_connections_cannot_double_execute(self):
        other_journal = Journal(self.root / "client.sqlite")
        other = GuardedClient(self.core, self.profile, other_journal, digest_key=b"d" * 32)
        op = self.op()
        try:
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                list(pool.map(lambda c: c.run(op, self.execute), [self.client, other]))
            self.assertEqual(self.effects(), 1)
        finally:
            other_journal.close()

    def test_failed_minimizer_no_payload_sent(self):
        with patch('spl_client.client.local_check', side_effect=ValueError('secret in unsafe exception')):
            self.assertEqual(self.client.run(self.op(), self.execute).action, 'BLOCK')
        self.assertEqual(self.core.requests, [])
        self.assertEqual(self.effects(), 0)

    def test_pending_capacity_is_bounded(self):
        profile = dataclasses.replace(self.profile, max_pending=1)
        client = GuardedClient(self.core, profile, self.journal, digest_key=b'd' * 32)
        self.assertEqual(client.run(self.op('review-me-1'), self.execute).action, 'REVIEW')
        self.assertEqual(client.run(self.op('review-me-2'), self.execute).action, 'BLOCK')
        self.assertEqual(len(client.pending), 1)

    def test_heartbeat_is_independent_of_agent_calls(self):
        beat = Heartbeat(self.client, interval=.01).start()
        try:
            time.sleep(.05)
        finally:
            beat.close()
        count = self.core.store.db.execute("SELECT count(*) FROM receipts").fetchone()[0]
        self.assertGreaterEqual(count, 1)
        self.assertEqual(self.core.requests, [])


def binding_test(field, value):
    def test(self):
        self.core.modify = lambda d: {**d, field: value}
        self.assertEqual(self.client.run(self.op(), self.execute).action, "BLOCK")
        self.assertEqual(self.effects(), 0)
    return test


for field, value in {"service_id": "other", "client_instance_id": "other", "profile_id": "other", "profile_version": "99",
                     "policy_version": "99", "operation_id": "other", "operation_revision": 9, "parameters_digest": "bad",
                     "attempt_id": "other", "data_mode": "CONTEXT", "action": "ALERT", "risk_score": 101,
                     "model_versions": None, "issued_at": "invalid", "valid_until": "2099-01-01T00:00:00Z"}.items():
    setattr(Enforcement, "test_reject_tampered_" + field, binding_test(field, value))


class ProtocolAndStorage(unittest.TestCase):
    def test_canonical_vectors(self):
        self.assertEqual(canonical({"я": "тест", "a": [1, True, None]}), '{"a":[1,true,null],"я":"тест"}'.encode())
        self.assertEqual(canonical({"b": 2, "a": 1}), canonical({"a": 1, "b": 2}))

    def test_duplicate_keys_float_depth_and_size_rejected(self):
        for raw in (b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":1.1}', b'"\xff"', b'[' * 18 + b'0' + b']' * 18, b'"' + b'a' * (256 * 1024) + b'"'):
            with self.subTest(raw_size=len(raw)), self.assertRaises(SafetyError):
                decode(raw)

    def test_queue_capacity_retry_and_durable_ack(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / "queue.sqlite", max_messages=4, max_bytes=4096, reserve_messages=2, reserve_bytes=1024)
            self.assertTrue(journal.enqueue("1", {"n": 1}))
            self.assertTrue(journal.enqueue("2", {"n": 2}))
            self.assertFalse(journal.enqueue("3", {"n": 3}))
            self.assertTrue(journal.enqueue("3", {"n": 3}, critical=True))
            self.assertTrue(journal.enqueue("4", {"n": 4}, critical=True))
            with self.assertRaises(SafetyError):
                journal.enqueue("5", {"n": 5}, critical=True)
            def down(_):
                raise ConnectionError()
            journal.flush(down, now=1)
            self.assertEqual(journal.queue_status()["messages"], 4)
            self.assertEqual(journal.flush(lambda _: None, now=1), 0)
            self.assertEqual(journal.flush(lambda _: None, now=100), 4)
            self.assertEqual(journal.queue_status()["telemetry_dropped"], 1)
            journal.close()

    def test_retry_limit_keeps_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / "queue.sqlite")
            journal.enqueue("a", {"n": 1}, critical=True)
            def down(_):
                raise ConnectionError()
            for i in range(8):
                journal.flush(down, now=i * 100)
            self.assertEqual(journal.queue_status()["stalled"], 1)
            journal.retry_stalled()
            self.assertEqual(journal.flush(lambda _: None), 1)
            journal.close()

    def test_event_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / "queue.sqlite")
            journal.enqueue("a", {"n": 1})
            with self.assertRaises(SafetyError):
                journal.enqueue("a", {"n": 2})
            journal.close()

    def test_minimum_self_security_and_health(self):
        monitor = SelfSecurity()
        for kind in ("LOGIN_FAILED", "ADMIN_CHANGE_DENIED", "MANIFEST_MISMATCH", "AUDIT_UNAVAILABLE"):
            monitor.event(kind)
        self.assertEqual(len(monitor.signals), 4)
        self.assertFalse(monitor.health()["audit_available"])
        self.assertNotIn("CONFIRMED_VIOLATION", json.dumps(monitor.signals))
        self.assertEqual(heartbeat_state(0, now=44), "OK")
        self.assertEqual(heartbeat_state(0, now=45), "UNAVAILABLE")

    def test_manifest_catches_missing_and_changed_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(verify_manifest(tmp, {"missing": "x"})["state"], "DEGRADED")
            Path(tmp, "x").write_text("changed")
            self.assertEqual(verify_manifest(tmp, {"x": "invalid"})["mismatches"], ["x"])
