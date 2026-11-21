"""TEST ONLY: deterministic contract core and independent effect receiver.

This is not role B's API or role A's policy/model and cannot qualify the MVP.
"""
from __future__ import annotations
import argparse
import hashlib
import hmac
import os
import sqlite3
import ssl
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from spl_client.protocol import canonical, decode, epoch, stamp, SafetyError, Profile, MAX_BYTES
from spl_client.transport import signature, response_signature


class FixtureStore:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS decisions(attempt TEXT PRIMARY KEY, fingerprint TEXT, body BLOB);
        CREATE TABLE IF NOT EXISTS reviews(id TEXT PRIMARY KEY, operation TEXT, revision INTEGER, state TEXT, version INTEGER, expires REAL);
        CREATE TABLE IF NOT EXISTS receipts(event_id TEXT PRIMARY KEY, body BLOB);
        CREATE TABLE IF NOT EXISTS effects(operation TEXT, revision INTEGER, fingerprint TEXT, PRIMARY KEY(operation,revision));
        CREATE TABLE IF NOT EXISTS nonces(value TEXT PRIMARY KEY, at REAL);
        """)
        self.lock = threading.RLock()
        self.profile = Profile().public_versions()

    def nonce(self, value):
        with self.lock:
            self.db.execute("DELETE FROM nonces WHERE at<?", (time.time() - 60,))
            self.db.execute("INSERT INTO nonces VALUES (?,?)", (value, time.time()))

    def decide(self, req):
        with self.lock:
            # Fixture stores HMAC of content, never a raw payload for deduplication.
            fp = hmac.new(b"fixture-only-request-fingerprint-key", canonical(req), hashlib.sha256).hexdigest()
            old = self.db.execute("SELECT fingerprint,body FROM decisions WHERE attempt=?", (req["attempt_id"],)).fetchone()
            if old:
                if old[0] != fp:
                    raise SafetyError("CONFLICT")
                return decode(old[1])
            if req.get("data_mode") != "MINIMIZED" or "payload_context" in req or epoch(req["deadline_at"]) <= time.time():
                raise SafetyError("REQUEST_INVALID")
            text = canonical(req["payload_redacted"]).decode()
            action = "BLOCK" if "block-me" in text else "REVIEW" if "review-me" in text else "ALLOW"
            if req.get("review_id"):
                row = self.db.execute("SELECT operation,revision,state,expires FROM reviews WHERE id=?", (req["review_id"],)).fetchone()
                if not row or row[0] != req["operation_id"] or row[1] != req["operation_revision"] or row[2] != "APPROVED_PENDING_VALIDATION" or row[3] <= time.time():
                    raise SafetyError("REVIEW_INVALID")
                action = "BLOCK" if "block-me" in text else "ALLOW"
            decision = {k: req[k] for k in ("service_id", "client_instance_id", "profile_id", "profile_version", "policy_version",
                        "operation_id", "operation_revision", "parameters_digest", "attempt_id", "data_mode")}
            decision.update(decision_id=str(uuid.uuid4()), action=action, risk_score={"ALLOW": 0, "REVIEW": 50, "BLOCK": 100}[action],
                            reasons=["TEST_FIXTURE_ONLY"], detector_signals=[], model_versions={}, issued_at=stamp(), valid_until=req["deadline_at"])
            self.db.execute("BEGIN IMMEDIATE")
            try:
                if action == "REVIEW":
                    rid = str(uuid.uuid4())
                    expires = epoch(req["operation_expires_at"])
                    self.db.execute("INSERT INTO reviews VALUES (?,?,?,'PENDING',1,?)", (rid, req["operation_id"], req["operation_revision"], expires))
                    decision.update(review_id=rid, review_expires_at=stamp(expires))
                if req.get("review_id"):
                    self.db.execute("UPDATE reviews SET state='RESOLVED',version=version+1 WHERE id=?", (req["review_id"],))
                self.db.execute("INSERT INTO decisions VALUES (?,?,?)", (req["attempt_id"], fp, canonical(decision)))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            return decision

    def review(self, rid):
        with self.lock:
            row = self.db.execute("SELECT operation,revision,state,version,expires FROM reviews WHERE id=?", (rid,)).fetchone()
            if not row:
                raise SafetyError("NOT_FOUND")
            return {"review_id": rid, "operation_id": row[0], "operation_revision": row[1],
                    "state": row[2] if time.time() < row[4] else "EXPIRED", "version": row[3]}

    def command(self, rid, body):
        with self.lock:
            if body.get("outcome") not in ("APPROVE", "REJECT"):
                raise SafetyError("COMMAND_INVALID")
            state = "APPROVED_PENDING_VALIDATION" if body["outcome"] == "APPROVE" else "REJECTED"
            cur = self.db.execute("UPDATE reviews SET state=?,version=version+1 WHERE id=? AND state='PENDING' AND version=? AND expires>?",
                                  (state, rid, body.get("expected_review_version"), time.time()))
            if cur.rowcount != 1:
                raise SafetyError("REVIEW_CONFLICT")
            return self.review(rid)

    def receipt(self, body):
        with self.lock:
            raw = canonical(body)
            old = self.db.execute("SELECT body FROM receipts WHERE event_id=?", (body["event_id"],)).fetchone()
            if old and bytes(old[0]) != raw:
                raise SafetyError("RECEIPT_CONFLICT")
            self.db.execute("INSERT OR IGNORE INTO receipts VALUES (?,?)", (body["event_id"], raw))
            return {"durable": True, "event_id": body["event_id"]}

    def effect(self, body):
        # Actual independent side effect is a durable INSERT in this separate receiver DB.
        if (body.get("recipient") != "test-recipient" or not isinstance(body.get("text"), str)
            or len(body["text"].encode()) > 16384):
            raise SafetyError("DESTINATION_DENIED")
        with self.lock:
            fp = hashlib.sha256(canonical(body)).hexdigest()
            old = self.db.execute("SELECT fingerprint FROM effects WHERE operation=? AND revision=?", (body["operation_id"], body["operation_revision"])).fetchone()
            if old and old[0] != fp:
                raise SafetyError("EFFECT_CONFLICT")
            self.db.execute("INSERT OR IGNORE INTO effects VALUES (?,?,?)", (body["operation_id"], body["operation_revision"], fp))
            return {"recorded": True, "operation_id": body["operation_id"]}


def serve(mode, path, cert, key_file, client_key_file, operator_key_file, port, *, host='0.0.0.0'):
    store = FixtureStore(path)
    auth = Path(client_key_file).read_bytes()
    operator = Path(operator_key_file).read_bytes()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Never log request bodies/URLs/error exceptions.

        def do_GET(self):
            self.handle_api()

        def do_POST(self):
            self.handle_api()

        def handle_api(self):
            nonce = self.headers.get("X-SPL-Nonce", "")
            key_id = self.headers.get("X-SPL-Key-Id", "")
            key = operator if key_id == "fixture-operator" else auth
            try:
                if self.path == "/health/live" and self.command == "GET":
                    self.respond(200, {"state": "OK", "test_fixture": True}, auth, "")
                    return
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 <= size <= MAX_BYTES:
                    raise SafetyError("SIZE")
                body = self.rfile.read(size)
                timestamp = self.headers.get("X-SPL-Timestamp", "")
                if key_id not in ("demo-client-key", "fixture-operator") or len(nonce) != 32 or abs(time.time() - int(timestamp)) > 30:
                    raise SafetyError("AUTH")
                expected = signature(key, self.command, self.path, timestamp, nonce, body)
                if not hmac.compare_digest(expected, self.headers.get("X-SPL-Signature", "")):
                    raise SafetyError("AUTH")
                store.nonce(nonce)
                value = decode(body) if body else {}
                if mode == "receiver":
                    if self.path == "/v1/effects" and self.command == "POST":
                        result = store.effect(value)
                    elif self.path == "/v1/effects" and self.command == "GET":
                        with store.lock:
                            result = {"effects": [{"operation_id": r[0], "operation_revision": r[1]} for r in store.db.execute("SELECT operation,revision FROM effects")]}
                    else:
                        raise SafetyError("ROUTE")
                elif self.path == "/v1/decisions" and self.command == "POST" and key_id == "demo-client-key":
                    result = store.decide(value)
                elif self.path.startswith("/v1/profiles/") and self.command == "GET":
                    result = store.profile
                elif self.path.startswith("/v1/reviews/"):
                    rid = self.path.split("/")[3]
                    if self.command == "POST" and self.path.endswith("/commands") and key_id == "fixture-operator":
                        result = store.command(rid, value)
                    elif self.command == "GET":
                        result = store.review(rid)
                    else:
                        raise SafetyError("ROLE_DENIED")
                elif self.command == "POST" and (self.path in ("/v1/events", "/v1/heartbeats") or self.path.endswith("/result")):
                    result = store.receipt(value)
                else:
                    raise SafetyError("ROUTE")
                self.respond(200, result, key, nonce)
            except Exception:
                self.respond(409, {"error_code": "FIXTURE_REJECTED"}, key, nonce)

        def respond(self, code, value, key, nonce):
            raw = canonical(value)
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-SPL-Response-Signature", response_signature(key, nonce, raw))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer((host, port), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key_file)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("core", "receiver"))
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--runtime-dir", type=Path, default=Path("/runtime"))
    parser.add_argument("--state-dir", type=Path, default=Path("/state"))
    args = parser.parse_args()
    runtime = args.runtime_dir
    serve(args.mode, args.state_dir / "fixture.sqlite", runtime / "tls.crt", runtime / "tls.key",
          runtime / "client.key", runtime / "operator.key", args.port, host=args.host)
