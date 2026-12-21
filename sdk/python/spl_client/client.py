"""Synchronous prevention with explicit in-memory REVIEW and no direct fallback."""
from __future__ import annotations
import time
import uuid
from dataclasses import dataclass, field, replace
from .protocol import CoreRateLimited, Operation, Profile, SafetyError, digest, local_check, stamp, epoch


@dataclass(frozen=True)
class Outcome:
    action: str
    execution_status: str
    reason: str
    operation_id: str
    value: object = field(default=None, repr=False)


class GuardedClient:
    def __init__(self, core, profile: Profile, journal, *, digest_key: bytes):
        if len(digest_key) < 32:
            raise SafetyError("KEY_TOO_SHORT")
        self.core, self.profile, self.journal, self.key = core, profile, journal, digest_key
        self.scope = profile.service_id + ":" + profile.client_instance_id
        self.pending = {}

    def capture(self, operation_type, parameters, **kwargs):
        return Operation.capture(operation_type, parameters, self.profile, **kwargs)

    def capture_output(self, chunks, *, recipient, **kwargs):
        """Consume the complete text stream before it can be submitted or released."""
        if recipient != self.profile.recipient:
            raise SafetyError("LOCAL_DESTINATION_DENIED")
        try:
            stream = iter((chunks,)) if isinstance(chunks, str) else iter(chunks)
        except TypeError:
            raise SafetyError("OUTPUT_BUFFER_INVALID") from None
        parts = []
        size = 0
        for chunk in stream:
            if not isinstance(chunk, str):
                raise SafetyError("OUTPUT_BUFFER_INVALID")
            if not chunk:
                continue
            if len(chunk) > self.profile.max_buffer_bytes - size:
                raise SafetyError("LOCAL_BUFFER_LIMIT")
            try:
                size += len(chunk.encode('utf-8'))
            except UnicodeError:
                raise SafetyError("OUTPUT_BUFFER_INVALID") from None
            if size > self.profile.max_buffer_bytes:
                raise SafetyError("LOCAL_BUFFER_LIMIT")
            parts.append(chunk)
        operation = replace(self.capture('output', {'recipient': recipient, 'text': ''.join(parts)}, **kwargs),
                            output_buffered=True)
        local_check(operation, self.profile)
        return operation

    def _live(self, op):
        if time.time() >= op.expires_at or time.monotonic() >= op.monotonic_expires:
            raise SafetyError("OPERATION_EXPIRED")

    def _profile_current(self):
        remote = self.core.profile(self.profile.profile_id)
        if remote != self.profile.public_versions():
            raise SafetyError("PROFILE_STALE")

    def _request(self, op, review_id=None):
        self._live(op)
        safe = local_check(op, self.profile)
        pace = getattr(self.core, "wait_for_operation", None)
        if pace is not None and review_id is None:
            pace(min(op.monotonic_expires - time.monotonic(), self.profile.attempt_seconds))
            self._live(op)
        self._profile_current()
        self._live(op)
        attempt = str(uuid.uuid4())
        request = {"schema_version": "1.0", "message_type": "DECISION_REQUEST",
                   "event_id": str(uuid.uuid4()), "timestamp": stamp(),
                   **self.profile.public_versions(), "correlation_id": op.operation_id,
                   "operation_id": op.operation_id, "operation_revision": op.revision,
                   "operation_type": op.operation_type, "criticality": "CRITICAL",
                   "parameters_digest": digest(self.key, op.signed_value()), "attempt_id": attempt,
                   "deadline_at": stamp(min(time.time() + self.profile.attempt_seconds, op.expires_at)),
                   "operation_expires_at": stamp(op.expires_at), "event_type": op.operation_type,
                   "phase": "before", "delivery_mode": "sync", "sensitivity": "SYNTHETIC",
                   "data_mode": "MINIMIZED", "payload_redacted": safe, "metadata": {}}
        if review_id:
            request.update(review_id=review_id, snapshot_retained=True)
        if op.output_buffered:
            request['metadata'] = {'output_buffer': 'complete-v1'}
        return request

    def _validate(self, op, request, decision):
        self._live(op)
        if not isinstance(decision, dict):
            raise SafetyError("DECISION_SCHEMA")
        for key in ("service_id", "client_instance_id", "profile_id", "profile_version", "policy_version",
                    "operation_id", "operation_revision", "parameters_digest", "attempt_id", "data_mode"):
            if decision.get(key) != request[key]:
                raise SafetyError("DECISION_BINDING")
        if (decision.get("action") not in ("ALLOW", "REVIEW", "BLOCK") or not isinstance(decision.get("decision_id"), str) or not decision.get("decision_id")
            or type(decision.get("risk_score")) is not int or not 0 <= decision["risk_score"] <= 100
            or not isinstance(decision.get("reasons"), list) or not all(isinstance(r, str) for r in decision["reasons"])
            or not isinstance(decision.get("detector_signals"), list) or not isinstance(decision.get("model_versions"), dict)):
            raise SafetyError("DECISION_SCHEMA")
        now = time.time()
        issued, valid = epoch(decision.get("issued_at")), epoch(decision.get("valid_until"))
        # Exact grant expiry is constrained even if a buggy/malicious core grants longer.
        if issued > now + 5 or issued > valid or now >= valid or valid > epoch(request["deadline_at"]) + 0.001 or valid > op.expires_at:
            raise SafetyError("DECISION_EXPIRED")
        if digest(self.key, op.signed_value()) != decision["parameters_digest"]:
            raise SafetyError("SNAPSHOT_CHANGED")
        local_check(op, self.profile)

    def _stop(self, op, reason, action="BLOCK"):
        # The reason is a local fixed code, never exception text from external components.
        body = {"schema_version": "1.0", "message_type": "ERROR", "event_id": str(uuid.uuid4()),
                "timestamp": stamp(), **self.profile.public_versions(), "correlation_id": op.operation_id,
                "operation_id": op.operation_id, "operation_revision": op.revision,
                "error_code": reason, "payload_redacted": {}, "metadata": {}, "retryable": False}
        try:
            self.journal.enqueue(body["event_id"], body, critical=True)
        except Exception:
            pass  # No effect; health/queue status must be inspected independently.
        return Outcome(action, "NOT_EXECUTED", reason, op.operation_id)

    def run(self, op: Operation, executor):
        if op.operation_id in self.pending:
            return self._stop(op, "ALREADY_PENDING", "REVIEW")
        return self._attempt(op, executor)

    def _attempt(self, op, executor, review_id=None):
        try:
            request = self._request(op, review_id)
            start = time.monotonic()
            decision = self.core.decide(request)
            if time.monotonic() - start >= self.profile.attempt_seconds:
                raise SafetyError("ATTEMPT_EXPIRED")
            self._validate(op, request, decision)
            action = decision["action"]
            if action == "REVIEW":
                expiry = epoch(decision.get("review_expires_at"))
                if not decision.get("review_id") or not time.time() < expiry <= min(op.expires_at, time.time() + self.profile.review_seconds) + 0.001:
                    raise SafetyError("REVIEW_INVALID")
                if len(self.pending) >= self.profile.max_pending:
                    raise SafetyError("PENDING_LIMIT")
                self.pending[op.operation_id] = (op, executor, decision["review_id"], expiry)
                self._report(decision, op, "APPLIED", "NOT_EXECUTED", "REVIEW_HELD")
                return Outcome("REVIEW", "NOT_EXECUTED", "REVIEW_HELD", op.operation_id)
            if action == "BLOCK":
                self._report(decision, op, "APPLIED", "NOT_EXECUTED", "CORE_BLOCK")
                return Outcome("BLOCK", "NOT_EXECUTED", "CORE_BLOCK", op.operation_id)
            # Fresh server version check immediately before claim and effect.
            self._profile_current()
            self._validate(op, request, decision)
            claimed, prior = self.journal.claim(self.scope, op, request["parameters_digest"])
            if not claimed:
                return Outcome("BLOCK", prior["execution_status"] if prior else "UNKNOWN", "DUPLICATE_NOT_REEXECUTED", op.operation_id)
        except CoreRateLimited:
            return self._stop(op, "CORE_RATE_LIMIT")
        except Exception:
            return self._stop(op, "CHECK_FAILED")

        # Everything below runs after durable STARTED; there is no automatic retry.
        try:
            self._validate(op, request, decision)  # Also cover time spent waiting for SQLite.
        except Exception:
            result = self._result(decision, op, "EXPIRED", "NOT_EXECUTED", "GRANT_EXPIRED_BEFORE_EFFECT")
            try:
                self.journal.finish(self.scope, op, result)
            except Exception:
                pass
            return Outcome("BLOCK", "NOT_EXECUTED", "GRANT_EXPIRED_BEFORE_EFFECT", op.operation_id)
        try:
            value = executor(op.parameters(), op.operation_id, op.revision)
            status = "SUCCEEDED"
        except Exception:
            # Generic exceptions cannot prove that an external effect did not occur.
            value, status = None, "UNKNOWN"
        result = self._result(decision, op, "APPLIED", status, "EXECUTION_COMPLETE" if status == "SUCCEEDED" else "RECONCILIATION_REQUIRED")
        try:
            self.journal.finish(self.scope, op, result)
        except Exception:
            return Outcome("BLOCK", "UNKNOWN", "LOCAL_AUDIT_FAILED", op.operation_id)
        self.deliver_results()
        return Outcome("ALLOW", status, result["reason_code"], op.operation_id, value)

    def _result(self, decision, op, enforcement, execution, code):
        return {"schema_version": "1.0", "message_type": "DECISION_RESULT", "event_id": decision["decision_id"] + ":" + enforcement + ":" + execution,
                **self.profile.public_versions(), "correlation_id": op.operation_id,
                "decision_id": decision["decision_id"], "operation_id": op.operation_id,
                "operation_revision": op.revision, "enforcement_status": enforcement,
                "execution_status": execution, "applied_at": stamp(), "reason_code": code}

    def _report(self, decision, op, enforcement, execution, code):
        body = self._result(decision, op, enforcement, execution, code)
        self.journal.enqueue(body["event_id"], body, critical=True)

    def deliver_results(self):
        for result in self.journal.pending_results(self.scope):
            try:
                self.core.result(result)
                self.journal.result_ack(self.scope, result["operation_id"], result["operation_revision"])
            except Exception:
                self.journal.result_failed(self.scope, result["operation_id"], result["operation_revision"])
                break  # Durable local result remains; no re-execution.

    def flush(self):
        self.deliver_results()
        def send(body):
            if body["message_type"] == "DECISION_RESULT":
                self.core.result(body)
            else:
                self.core.event(body)
        return self.journal.flush(send)

    def resume(self, operation_id):
        if operation_id not in self.pending:
            return Outcome("BLOCK", "NOT_EXECUTED", "SNAPSHOT_MISSING", operation_id)
        op, executor, review_id, expires = self.pending[operation_id]
        try:
            self._live(op)
            if time.time() >= expires:
                raise SafetyError("REVIEW_EXPIRED")
            status = self.core.review(review_id)
            if status.get("review_id") != review_id or status.get("operation_id") != op.operation_id or status.get("operation_revision") != op.revision:
                raise SafetyError("REVIEW_BINDING")
            state = status.get("state")
            if state == "PENDING":
                return Outcome("REVIEW", "NOT_EXECUTED", "REVIEW_HELD", operation_id)
            del self.pending[operation_id]
            if state == "APPROVED_PENDING_VALIDATION":
                return self._attempt(op, executor, review_id)
            return self._stop(op, "REVIEW_CLOSED")
        except CoreRateLimited:
            self.pending.pop(operation_id, None)
            return self._stop(op, "CORE_RATE_LIMIT")
        except Exception:
            self.pending.pop(operation_id, None)
            return self._stop(op, "REVIEW_CHECK_FAILED")

    def cancel(self, operation_id):
        entry = self.pending.pop(operation_id, None)
        return self._stop(entry[0], "TASK_CANCELLED") if entry else Outcome("BLOCK", "NOT_EXECUTED", "SNAPSHOT_MISSING", operation_id)

    def wait(self, operation_id, *, poll_seconds=1):
        if poll_seconds < 0.1:
            raise SafetyError("POLL_LIMIT")
        while True:
            result = self.resume(operation_id)
            if result.action != "REVIEW":
                return result
            time.sleep(poll_seconds)
