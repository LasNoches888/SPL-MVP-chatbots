"""TLS verification is mandatory. No insecure mode, redirects or proxy inheritance."""
from __future__ import annotations
import hashlib
import hmac
import http.client
import ssl
import time
import uuid
from urllib.parse import urlsplit, quote
from .protocol import CoreRateLimited, SafetyError, canonical, decode, epoch, MAX_BYTES


def signature(key, method, path, timestamp, nonce, body):
    message = "\n".join((method, path, timestamp, nonce, hashlib.sha256(body).hexdigest())).encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def response_signature(key, nonce, body):
    return hmac.new(key, b"response\n" + nonce.encode() + b"\n" + body, hashlib.sha256).hexdigest()


def _seconds_or_count(response, name):
    raw = response.getheader(name, "")
    return int(raw) if raw and len(raw) <= 6 and raw.isascii() and raw.isdigit() else None


class HTTPSCore:
    _next_operation = 0.0

    def __init__(self, url, *, ca_file, key_id, key, timeout=15):
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.path not in ("", "/") or parts.query or parts.fragment:
            raise SafetyError("CORE_URL")
        if len(key) < 32 or not key_id or not 0 < timeout <= 15:
            raise SafetyError("AUTH_CONFIG")
        self.host, self.port = parts.hostname, parts.port or 443
        self.context = ssl.create_default_context(cafile=str(ca_file))
        self.key_id, self.key, self.timeout = key_id, key, timeout

    def wait_for_operation(self, remaining):
        """Pace a serial SDK producer before issuing an attempt, never extend its lifetime."""
        delay = self._next_operation - time.monotonic()
        if delay > 0:
            if delay >= min(remaining, self.timeout):
                raise CoreRateLimited()
            time.sleep(delay)

    def _pace(self, response):
        # Two profile reads, one decision and its result. Only use server hints
        # for scheduling. Never cache a profile or skip the pre-effect check.
        remaining = _seconds_or_count(response, "RateLimit-Remaining")
        reset = _seconds_or_count(response, "RateLimit-Reset")
        if remaining is None or not reset or reset > 60:
            return
        now = time.monotonic()
        if remaining < 4:
            self._next_operation = now + reset
        elif remaining <= reset * 4:
            self._next_operation = now + 4 * reset / remaining
        else:
            self._next_operation = now

    def call(self, method, path, value=None, *, timeout=None):
        if not path.startswith("/v1/") or "\n" in path or "\r" in path:
            raise SafetyError("API_PATH")
        raw = canonical(value) if value is not None else b""
        # Retry only explicit refusals on reads and idempotent SPL writes.
        # A receiver effect or a command must never be resubmitted here.
        retryable = method == "GET" or (method == "POST" and (
            path in ("/v1/decisions", "/v1/events", "/v1/heartbeats")
            or (path.startswith("/v1/operations/") and path.endswith("/result"))))
        end = time.monotonic() + min(self.timeout, timeout if timeout is not None else self.timeout)
        for retry in range(3):
            budget = end - time.monotonic()
            if budget <= 0:
                raise CoreRateLimited()
            try:
                return self._send(method, path, raw, budget)
            except CoreRateLimited as error:
                delay = max(error.retry_after or 0, 0.25 * 2 ** retry)
                if not retryable or retry == 2 or time.monotonic() + delay >= end:
                    raise
                time.sleep(delay)

    def _send(self, method, path, raw, timeout):
        timestamp, nonce = str(int(time.time())), uuid.uuid4().hex
        headers = {"Content-Type": "application/json", "X-SPL-Key-Id": self.key_id,
                   "X-SPL-Timestamp": timestamp, "X-SPL-Nonce": nonce,
                   "X-SPL-Signature": signature(self.key, method, path, timestamp, nonce, raw)}
        connection = http.client.HTTPSConnection(self.host, self.port, context=self.context,
                                                 timeout=timeout)
        try:
            connection.request(method, path, body=raw, headers=headers)
            response = connection.getresponse()
            body = response.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise SafetyError("RESPONSE_SIZE")
            if response.status == 429:
                raise CoreRateLimited(retry_after=_seconds_or_count(response, "Retry-After"))
            if response.status not in (200, 201, 202):
                raise SafetyError("CORE_REJECTED")
            supplied = response.getheader("X-SPL-Response-Signature", "")
            if not hmac.compare_digest(supplied, response_signature(self.key, nonce, body)):
                raise SafetyError("RESPONSE_AUTH")
            decoded = decode(body)
            self._pace(response)
            return decoded
        except SafetyError:
            raise
        except Exception:
            raise SafetyError("CORE_UNAVAILABLE") from None
        finally:
            connection.close()

    def decide(self, request):
        return self.call("POST", "/v1/decisions", request, timeout=max(0.01, min(15, epoch(request["deadline_at"]) - time.time())))

    def profile(self, profile_id):
        return self.call("GET", "/v1/profiles/" + quote(profile_id, safe=""))

    def review(self, review_id):
        return self.call("GET", "/v1/reviews/" + quote(review_id, safe=""))

    def result(self, result):
        reply = self.call("POST", "/v1/operations/" + quote(result["operation_id"], safe="") + "/result", result)
        if reply.get("durable") is not True or reply.get("event_id") != result["event_id"]:
            raise SafetyError("RESULT_NOT_DURABLE")

    def event(self, body):
        reply = self.call("POST", "/v1/heartbeats" if body.get("message_type") == "HEARTBEAT" else "/v1/events", body)
        if reply.get("durable") is not True or reply.get("event_id") != body.get("event_id"):
            raise SafetyError("EVENT_NOT_DURABLE")
