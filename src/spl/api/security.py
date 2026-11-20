import hashlib
import hmac
import math
import re
import time
from threading import Lock

from src.spl.ingestion.wire import Fault, MAX_BYTES


class RateLimit:
    def __init__(self, maximum, interval):
        self.maximum = maximum
        self.interval = interval
        self.window = -1
        self.count = 0
        self.lock = Lock()

    def hit(self):
        with self.lock:
            now = time.monotonic()
            window = int(now // self.interval)
            reset = math.ceil((window + 1) * self.interval - now)
            if window != self.window:
                self.window, self.count = window, 0
            if self.count >= self.maximum:
                raise RateLimited(reset)
            self.count += 1
            return self.maximum - self.count, reset


class RateLimited(Fault):
    def __init__(self, retry_after):
        super().__init__(429, 'RATE_LIMIT')
        self.retry_after = retry_after


async def limited_body(request, maximum=MAX_BYTES):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > maximum:
            raise Fault(413, 'MESSAGE_SIZE')
        body.extend(chunk)
    return bytes(body)


def authenticate(request, raw, settings):
    if request.url.scheme != 'https':
        raise Fault(403, 'HTTPS_REQUIRED')
    if request.scope['query_string']:
        raise Fault(400, 'QUERY_UNSUPPORTED')
    names = ('key-id', 'timestamp', 'nonce', 'signature')
    values = [request.headers.getlist('x-spl-' + name) for name in names]
    if any(len(value) != 1 or not value[0].isascii() for value in values):
        raise Fault(401, 'AUTH_INVALID')
    key_id, timestamp, nonce, signature = (value[0] for value in values)
    if (key_id != settings.key_id or not re.fullmatch(r'[0-9]{1,12}', timestamp)
            or abs(int(time.time()) - int(timestamp)) > 30 or not re.fullmatch(r'[0-9a-f]{32}', nonce)
            or not re.fullmatch(r'[0-9a-f]{64}', signature)):
        raise Fault(401, 'AUTH_INVALID')
    path = request.scope['raw_path'].decode('ascii')
    material = '\n'.join((request.method, path, timestamp, nonce, hashlib.sha256(raw).hexdigest())).encode()
    expected = hmac.digest(settings.client_key, material, 'sha256').hex()
    if not hmac.compare_digest(expected, signature):
        raise Fault(401, 'AUTH_INVALID')
    return nonce, int(timestamp)


def response_signature(key, nonce, body):
    return hmac.digest(key, b'response\n' + nonce.encode() + b'\n' + body, 'sha256').hex()
