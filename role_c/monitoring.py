import hashlib
import json
import threading
import time
import uuid
from pathlib import Path
from spl_client.protocol import stamp


class Heartbeat:
    """Independent of agent load. Safe counters only; no prompts or arguments."""
    def __init__(self, client, interval=15):
        self.client, self.interval = client, interval
        self.stop_event = threading.Event()
        self.thread = None
        self.last_error = None

    def tick(self):
        body = {"schema_version": "1.0", "message_type": "HEARTBEAT", "event_id": str(uuid.uuid4()),
                "timestamp": stamp(), **self.client.profile.public_versions(),
                "correlation_id": "heartbeat", "payload_redacted": {},
                "metadata": self.client.journal.queue_status()}
        try:
            self.client.journal.enqueue(body["event_id"], body)
            self.client.flush()
            self.last_error = None
        except Exception:
            self.last_error = "HEARTBEAT_FAILED"

    def start(self):
        if self.thread:
            return self
        def loop():
            while not self.stop_event.is_set():
                self.tick()
                self.stop_event.wait(self.interval)
        self.thread = threading.Thread(target=loop, daemon=True)
        self.thread.start()
        return self

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=16)


def heartbeat_state(last_seen, *, now=None):
    return "UNAVAILABLE" if (time.time() if now is None else now) - last_seen >= 45 else "OK"


def verify_manifest(root, manifest):
    root = Path(root).resolve()
    mismatches = []
    for relative, expected in manifest.items():
        candidate = (root / relative).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            mismatches.append(relative)
        elif hashlib.sha256(candidate.read_bytes()).hexdigest() != expected:
            mismatches.append(relative)
    return {"state": "DEGRADED" if mismatches else "OK", "rule": "STARTUP_INTEGRITY", "mismatches": mismatches}


class SelfSecurity:
    """MVP minimum; events come from B's authentication/admin audit boundary."""
    def __init__(self):
        self.audit_available = True
        self.signals = []

    def event(self, kind):
        if kind not in ("LOGIN_FAILED", "ADMIN_CHANGE_DENIED", "MANIFEST_MISMATCH", "AUDIT_UNAVAILABLE"):
            return
        if kind == "AUDIT_UNAVAILABLE":
            self.audit_available = False
        self.signals.append({"rule": kind, "observed_at": stamp(),
                             "category": "TECHNICAL_FAILURE" if kind == "AUDIT_UNAVAILABLE" else "SUSPICIOUS_ACTIVITY"})
        del self.signals[:-256]

    def health(self):
        return {"state": "OK" if self.audit_available else "UNAVAILABLE", "audit_available": self.audit_available}
