"""MVP latency harness for integrated real A/B core. Not a model accuracy test.

Example: python scripts/role_c_benchmark.py --corpus corpus.jsonl --runtime ...
  --core-url https://core.example:8443 --path fast --output fast.json
Pass 200+ independent rows: {"operation_type":"input", "parameters":{"text":"..."}}.
Use a trusted B profile routing every row through the requested model path.
"""
import argparse
import json
import math
import pathlib
import sys
import tempfile
import time

root = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root), str(root / "sdk/python")]
from spl_client import GuardedClient, Journal, Profile, HTTPSCore
from role_c.acceptance import TracedCore, load_corpus, measure_operation


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--corpus", type=pathlib.Path, required=True)
    p.add_argument("--runtime", type=pathlib.Path)
    p.add_argument("--core-url")
    p.add_argument("--dispatch-config", type=pathlib.Path)
    p.add_argument("--path", choices=("fast", "llm"), required=True)
    p.add_argument("--output", type=pathlib.Path, required=True)
    p.add_argument("--warmup-seconds", type=int, default=300)
    p.add_argument("--pace-seconds", type=float, default=1.6)
    p.add_argument("--pilot", action="store_true")
    args = p.parse_args()
    if args.dispatch_config and (args.runtime or args.core_url) or not args.dispatch_config and not (args.runtime and args.core_url):
        p.error("Pass --dispatch-config or both --runtime and --core-url")
    try:
        rows = load_corpus(args.corpus, minimum=1 if args.pilot else 200)
    except ValueError as exc:
        p.error(str(exc))
    if not args.pilot and any(row["operation_type"] not in ("input", "tool_result") for row in rows):
        p.error("Acceptance compares text routes. Use --pilot for structured operations.")
    if args.warmup_seconds < (0 if args.pilot else 300) or not 0 <= args.pace_seconds < math.inf:
        p.error("Invalid warmup or pacing")
    if args.dispatch_config:
        from role_c.dispatcher import configured_clients
        configured, _ = configured_clients(args.dispatch_config)
        core, profile, digest_key = configured.core, configured.profile, configured.key
        configured.journal.close()
    else:
        core = HTTPSCore(args.core_url, ca_file=args.runtime / "tls.crt", key_id="demo-client-key", key=(args.runtime / "client.key").read_bytes())
        profile, digest_key = Profile(), (args.runtime / "digest.key").read_bytes()
    traced = TracedCore(core)
    latencies, errors, route_mismatches, records = [], 0, 0, []
    with tempfile.TemporaryDirectory() as tmp:
        journal = Journal(pathlib.Path(tmp) / "benchmark.sqlite")
        client = GuardedClient(traced, profile, journal, digest_key=digest_key)

        end = time.monotonic() + args.warmup_seconds
        while time.monotonic() < end:
            measure_operation(client, rows[0], args.pace_seconds)
        for row in rows:
            op, result, elapsed = measure_operation(client, row, args.pace_seconds)
            decision = traced.decision or {}
            signals = {signal.get("detector") for signal in decision.get("detector_signals", [])}
            failed_check = any(signal.get("detail", {}).get("required") and (
                signal.get("status") != "OK" or signal.get("detail", {}).get("data_sufficiency") != "SUFFICIENT"
            ) for signal in decision.get("detector_signals", []))
            operation_type = row["operation_type"]
            if operation_type in ("input", "tool_result"):
                expected = {"D1", "QWEN_4B"} if args.path == "llm" else {"D1"}
            else:
                # The structured fast path runs deterministic checks and emits no model signals.
                expected = None if args.path == "llm" else set()
            route_ok = bool(decision) and signals == expected
            route_mismatches += int(not route_ok)
            technical_error = result.reason not in ("EXECUTION_COMPLETE", "CORE_BLOCK", "REVIEW_HELD")
            technical_error |= failed_check or not route_ok
            errors += int(technical_error)
            latencies.append(max(15, elapsed) if technical_error else elapsed)
            records.append({"operation_id": op.operation_id, "operation_type": operation_type,
                            "seconds": elapsed, "reason": result.reason,
                            "action": result.action, "detectors": sorted(signal for signal in signals if signal),
                            "model_versions": decision.get("model_versions", {}), "route_ok": route_ok})
        journal.close()
    ordered = sorted(latencies)
    p95 = ordered[math.ceil(.95 * len(ordered)) - 1]
    report = {"scope": "CLIENT_COMPLETE_PATH_ONLY", "pilot": args.pilot, "requested_path": args.path, "count": len(rows),
              "warmup_seconds": args.warmup_seconds, "concurrency": 1, "p95_seconds": p95,
              "errors": errors, "route_mismatches": route_mismatches, "error_fraction": errors / len(rows), "records": records,
              "client_thresholds_pass": not args.pilot and p95 <= (1 if args.path == "fast" else 8) and errors / len(rows) <= .02,
              "limitations": ["Verify routing/model versions and <=2000/256 token limits in independent core trace",
                              "Infer latency, peak RAM/VRAM, hardware passport and model accuracy are separate measurements",
                              "This report alone is not full MVP acceptance; fixtures do not qualify"]}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "records"}))


if __name__ == "__main__":
    main()
