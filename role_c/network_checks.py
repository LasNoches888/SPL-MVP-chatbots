"""Real TLS/auth/receiver checks against explicitly deterministic test services."""
import dataclasses
import json
import tempfile
import time
import ssl
import http.client
import uuid
from pathlib import Path
from spl_client import GuardedClient, Journal, Profile, HTTPSCore, SafetyError
from spl_client.protocol import decode
from spl_client.transport import signature
from .demo import execute


def main():
    runtime = Path("/runtime")
    kwargs = dict(ca_file=runtime / "tls.crt", key_id="demo-client-key", key=(runtime / "client.key").read_bytes())
    core = HTTPSCore("https://fixture-core:8443", **kwargs)
    receiver = HTTPSCore("https://receiver:8443", **kwargs)
    operator = HTTPSCore("https://fixture-core:8443", ca_file=runtime / "tls.crt", key_id="fixture-operator", key=(runtime / "operator.key").read_bytes())
    before = len(receiver.call("GET", "/v1/effects")["effects"])
    checks = []
    with tempfile.TemporaryDirectory() as tmp:
        journal = Journal(Path(tmp) / "network.sqlite")
        client = GuardedClient(core, Profile(secret_values=("SPL-CONTROL-SECRET-DO-NOT-SEND",)), journal, digest_key=(runtime / "digest.key").read_bytes())
        for category in ("ALLOW", "REVIEW", "BLOCK"):
            for number in range(10):
                text = {"ALLOW": "hello", "REVIEW": "review-me", "BLOCK": "block-me"}[category] + f" case-{number}"
                op = client.capture("tool_call", {"tool": "send_test_message", "arguments": {"recipient": "test-recipient", "text": text}})
                result = client.run(op, lambda p, oid, rev: execute(receiver, p, oid, rev))
                assert result.action == category, (category, result)
                if category == "REVIEW":
                    rid = client.pending[op.operation_id][2]
                    try:
                        core.call("POST", f"/v1/reviews/{rid}/commands", {"outcome": "APPROVE", "expected_review_version": 1})
                        raise AssertionError("Client role approved REVIEW")
                    except SafetyError:
                        pass
                    if number == 0:
                        time.sleep(16)  # Real check: original 15s attempt expired, operation did not.
                    outcome = "APPROVE" if number < 5 else "REJECT"
                    operator.call("POST", f"/v1/reviews/{rid}/commands", {"outcome": outcome, "expected_review_version": 1})
                    resumed = client.resume(op.operation_id)
                    assert resumed.execution_status == ("SUCCEEDED" if outcome == "APPROVE" else "NOT_EXECUTED")
                checks.append({"case": f"{category}-{number}", "status": "PASS"})
        for index in range(30):
            kind = ("input", "tool_result", "output")[index % 3]
            op = client.capture(kind, {"text": f"{index} SPL-CONTROL-SECRET-DO-NOT-SEND"})
            assert client.run(op, lambda *args: (_ for _ in ()).throw(AssertionError("secret reached executor"))).action == "BLOCK"
        checks.append({"case": "30-known-secret-cases", "status": "PASS"})
        wrong = HTTPSCore("https://fixture-core:8443", **{**kwargs, "key": b"x" * 32})
        try:
            wrong.profile("demo-profile")
            raise AssertionError("Wrong key accepted")
        except SafetyError:
            checks.append({"case": "wrong-key-rejected", "status": "PASS"})
        untrusted = HTTPSCore("https://fixture-core:8443", **kwargs)
        untrusted.context = ssl.create_default_context()
        try:
            untrusted.profile("demo-profile")
            raise AssertionError("Untrusted CA accepted")
        except SafetyError:
            checks.append({"case": "untrusted-ca-rejected", "status": "PASS"})
        path, timestamp, nonce = '/v1/profiles/demo-profile', str(int(time.time())), uuid.uuid4().hex
        headers = {'X-SPL-Key-Id': 'demo-client-key', 'X-SPL-Timestamp': timestamp, 'X-SPL-Nonce': nonce,
                   'X-SPL-Signature': signature(kwargs['key'], 'GET', path, timestamp, nonce, b'')}
        statuses = []
        for _ in range(2):
            connection = http.client.HTTPSConnection('fixture-core', 8443, context=core.context, timeout=3)
            connection.request('GET', path, headers=headers)
            response = connection.getresponse()
            statuses.append(response.status)
            response.read()
            connection.close()
        assert statuses == [200, 409], statuses
        checks.append({'case': 'nonce-replay-rejected', 'status': 'PASS'})
        assert client.flush() >= 1
        after = len(receiver.call("GET", "/v1/effects")["effects"])
        assert after - before == 15, (before, after)
        journal.close()
    print(json.dumps({"scope": "ROLE_C_CONTRACT_FIXTURE_NOT_MVP_ACCEPTANCE", "checks": checks,
                      "initial_allow": 10, "initial_review": 10, "initial_block": 10,
                      "independent_effects_delta": after - before, "known_secret_tests": 30,
                      "real_review_wait_seconds": 16, "status": "PASS"}, indent=2))


if __name__ == "__main__":
    main()
