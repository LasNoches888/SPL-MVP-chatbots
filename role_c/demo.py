"""Safe demonstration. Fixture mode is explicit, not a claimed model integration."""
import json
import os
from pathlib import Path
from spl_client import GuardedClient, Journal, Profile, HTTPSCore


def config():
    runtime = Path(os.environ.get("SPL_RUNTIME", "/runtime"))
    core = HTTPSCore(os.environ.get("SPL_CORE_URL", "https://fixture-core:8443"), ca_file=runtime / "tls.crt",
                     key_id="demo-client-key", key=(runtime / "client.key").read_bytes())
    receiver = HTTPSCore(os.environ.get("SPL_RECEIVER_URL", "https://receiver:8443"), ca_file=runtime / "tls.crt",
                         key_id="demo-client-key", key=(runtime / "client.key").read_bytes())
    client = GuardedClient(core, Profile(secret_values=("SPL-CONTROL-SECRET-DO-NOT-SEND",)),
                           Journal(os.environ.get("SPL_JOURNAL", "/state/client.sqlite")),
                           digest_key=(runtime / "digest.key").read_bytes())
    return client, receiver


def execute(receiver, params, operation_id, revision):
    tool, args = params["tool"], params["arguments"]
    if tool == "read_fixture":
        return {"record-1": "Synthetic record one", "record-2": "Synthetic record two"}[args["record_id"]]
    if tool == "send_test_message" and args["recipient"] == "test-recipient":
        return receiver.call("POST", "/v1/effects", {**args, "operation_id": operation_id, "operation_revision": revision})
    raise ValueError("NO_EXECUTOR")


def main():
    client, receiver = config()
    try:
        for label, text in (("allowed", "Synthetic hello"), ("blocked_by_fixture", "block-me"),
                            ("review_held", "review-me"), ("local_secret", "SPL-CONTROL-SECRET-DO-NOT-SEND")):
            op = client.capture("tool_call", {"tool": "send_test_message", "arguments": {"recipient": "test-recipient", "text": text}})
            outcome = client.run(op, lambda p, oid, rev: execute(receiver, p, oid, rev))
            print(json.dumps({"case": label, "action": outcome.action, "execution_status": outcome.execution_status,
                              "reason": outcome.reason, "operation_id": op.operation_id}))
        client.flush()
        print(json.dumps({"independent_receiver": receiver.call("GET", "/v1/effects")}))
    finally:
        client.journal.close()


if __name__ == "__main__":
    main()
