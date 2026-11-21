"""Durable state WITHOUT original payloads. SQLite WAL + FULL synchronization."""
from __future__ import annotations

import sqlite3
import threading
import time
import random
from pathlib import Path
from .protocol import SafetyError, canonical, decode


class Journal:
    def __init__(self, path, *, max_messages=1000, max_bytes=4 * 1024 * 1024,
                 reserve_messages=100, reserve_bytes=512 * 1024):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.limits = (max_messages, max_bytes, reserve_messages, reserve_bytes)
        if not (0 <= reserve_messages < max_messages and 0 <= reserve_bytes < max_bytes):
            raise SafetyError("QUEUE_CONFIG")
        self.db = sqlite3.connect(path, timeout=5, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA max_page_count=16384")  # 64 MiB at default 4 KiB pages; fail closed.
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS executions (
          scope TEXT NOT NULL, operation_id TEXT NOT NULL, revision INTEGER NOT NULL,
          digest TEXT NOT NULL, state TEXT NOT NULL, result BLOB, delivered INTEGER NOT NULL DEFAULT 0,
          tries INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
          PRIMARY KEY(scope,operation_id,revision));
        CREATE TABLE IF NOT EXISTS outbox (
          event_id TEXT PRIMARY KEY, body BLOB NOT NULL, priority INTEGER NOT NULL,
          tries INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS counters (name TEXT PRIMARY KEY, value INTEGER NOT NULL);
        """)

    def close(self):
        with self.lock:
            self.db.close()

    def _count(self, name):
        self.db.execute("INSERT INTO counters VALUES (?,1) ON CONFLICT(name) DO UPDATE SET value=value+1", (name,))

    def counters(self):
        with self.lock:
            return dict(self.db.execute("SELECT name,value FROM counters"))

    def claim(self, scope, op, fingerprint):
        """Unique claim survives process races; never allow a second executor."""
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self.db.execute("SELECT digest,state,result FROM executions WHERE scope=? AND operation_id=? AND revision=?",
                                      (scope, op.operation_id, op.revision)).fetchone()
                if row:
                    if row[0] != fingerprint:
                        raise SafetyError("OPERATION_CONFLICT")
                    self.db.execute("COMMIT")
                    return False, decode(row[2]) if row[2] else None
                self.db.execute("INSERT INTO executions(scope,operation_id,revision,digest,state) VALUES (?,?,?,?, 'STARTED')",
                                (scope, op.operation_id, op.revision, fingerprint))
                self.db.execute("COMMIT")
                return True, None
            except Exception:
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                raise

    def finish(self, scope, op, result):
        with self.lock:
            self.db.execute("UPDATE executions SET state=?,result=?,delivered=0 WHERE scope=? AND operation_id=? AND revision=?",
                            (result["execution_status"], canonical(result), scope, op.operation_id, op.revision))

    def pending_results(self, scope):
        with self.lock:
            return [decode(row[0]) for row in self.db.execute(
                "SELECT result FROM executions WHERE scope=? AND delivered=0 AND result IS NOT NULL AND tries<5 AND next_at<=? LIMIT 50", (scope, time.time()))]

    def unconfirmed_count(self):
        """Include delayed, stalled and unresolved executions as well as queued events."""
        with self.lock:
            return self.db.execute(
                "SELECT (SELECT count(*) FROM executions WHERE delivered=0) + (SELECT count(*) FROM outbox)"
            ).fetchone()[0]

    def result_failed(self, scope, op_id, revision):
        with self.lock:
            self.db.execute("UPDATE executions SET tries=tries+1,next_at=? WHERE scope=? AND operation_id=? AND revision=?",
                            (time.time() + 60, scope, op_id, revision))

    def result_ack(self, scope, op_id, revision):
        with self.lock:
            self.db.execute("UPDATE executions SET delivered=1 WHERE scope=? AND operation_id=? AND revision=?",
                            (scope, op_id, revision))

    def unresolved(self, scope):
        with self.lock:
            return [{"operation_id": r[0], "operation_revision": r[1], "execution_status": "UNKNOWN"}
                    for r in self.db.execute("SELECT operation_id,revision FROM executions WHERE scope=? AND state='STARTED'", (scope,))]

    def enqueue(self, event_id, body, *, critical=False):
        raw = canonical(body)
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                old = self.db.execute("SELECT body FROM outbox WHERE event_id=?", (event_id,)).fetchone()
                if old:
                    if bytes(old[0]) != raw:
                        raise SafetyError("EVENT_CONFLICT")
                    self.db.execute("COMMIT")
                    return True
                count, size = self.db.execute("SELECT count(*),coalesce(sum(length(body)),0) FROM outbox").fetchone()
                n, b, rn, rb = self.limits
                if count + 1 > n - (0 if critical else rn) or size + len(raw) > b - (0 if critical else rb):
                    self._count("critical_queue_full" if critical else "telemetry_dropped")
                    self.db.execute("COMMIT")
                    if critical:
                        raise SafetyError("CRITICAL_QUEUE_FULL")
                    return False
                self.db.execute("INSERT INTO outbox(event_id,body,priority) VALUES (?,?,?)", (event_id, raw, int(critical)))
                self.db.execute("COMMIT")
                return True
            except Exception:
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                raise

    def flush(self, sender, *, limit=50, max_attempts=5, now=None):
        """sender acknowledges only after durable remote persistence, otherwise raises.

        Exhausted records remain durable and visible; manual retry resets backoff.
        No busy retry loop and no silent eviction of critical data.
        """
        now = time.time() if now is None else now
        with self.lock:
            rows = list(self.db.execute("SELECT event_id,body,tries FROM outbox WHERE next_at<=? AND tries<? ORDER BY priority DESC,rowid LIMIT ?",
                                        (now, max_attempts, limit)))
        sent = 0
        for event_id, body, tries in rows:
            try:
                sender(decode(body))
            except Exception:
                with self.lock:
                    self.db.execute("UPDATE outbox SET tries=tries+1,next_at=? WHERE event_id=?",
                                    (now + min(60, 2**tries) + random.uniform(0, .2), event_id))
                    self._count("delivery_errors")
            else:
                with self.lock:
                    self.db.execute("DELETE FROM outbox WHERE event_id=?", (event_id,))
                sent += 1
        return sent

    def queue_status(self):
        with self.lock:
            n, size, stalled = self.db.execute("SELECT count(*),coalesce(sum(length(body)),0),coalesce(sum(tries>=5),0) FROM outbox").fetchone()
            return {"messages": n, "bytes": size, "stalled": stalled, **self.counters()}

    def retry_stalled(self):
        with self.lock:
            self.db.execute("UPDATE outbox SET tries=0,next_at=0 WHERE tries>=5")
            self.db.execute("UPDATE executions SET tries=0,next_at=0 WHERE delivered=0")
