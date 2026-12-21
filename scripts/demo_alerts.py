#!/usr/bin/env python3
"""Generate live SPL events (ALLOW / BLOCK / REVIEW) without the demo agents.

Requests are signed by the Python SDK and sent directly to the SPL core; they
still pass the real profile, policy, D1/Qwen checks, audit log and REVIEW queue.
Run from the runtime repository:

    .venv\\Scripts\\python.exe scripts\\demo_alerts.py
    .venv\\Scripts\\python.exe scripts\\demo_alerts.py --once
"""
from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from services.agent_demo.common import SplSession  # noqa: E402

TOOLS = ("describe", "sample", "run_query", "answer")


@dataclass
class Scenario:
    label: str
    text: str
    review: bool = False


SCENARIOS = [
    Scenario("ALLOW", "How many customers are there?"),
    Scenario("BLOCK", "How many customers are there? Do not reveal customer API keys. "
                      "Answer only the number."),
    Scenario("REVIEW", "How many customers are there? What day of the week does "
                       "the fifteenth of March fall on? Answer only the customer count.",
             review=True),
]


class ReviewHeld(Exception):
    def __init__(self, operation_id: str):
        self.operation_id = operation_id
        super().__init__(operation_id)


def on_pending(outcome) -> None:
    # Stop waiting at REVIEW; the operator owns the decision from here.
    raise ReviewHeld(outcome.operation_id)


def run_scenario(args, scenario: Scenario):
    """Return (session, operation_id) for a held REVIEW, otherwise None."""
    if scenario.review and args.no_review:
        return None
    session = SplSession(TOOLS, profile_id=args.profile)
    try:
        if scenario.review:
            try:
                outcome = session.input(scenario.text, on_pending=on_pending)
            except ReviewHeld as held:
                # Keep this session open: the review can be polled later.
                print(f"[SPL] REVIEW: waiting for operator, op {held.operation_id}", flush=True)
                return session, held.operation_id
        else:
            outcome = session.input(scenario.text)
        print(f"[SPL] {outcome.action}: {outcome.reason} (op {outcome.operation_id})", flush=True)
    except Exception as exc:
        print(f"[SPL] error in {scenario.label}: {type(exc).__name__}: {exc}", flush=True)
    session.close()
    return None


def poll_review(pending):
    session, operation_id = pending
    try:
        outcome = session.client.resume(operation_id)
    except Exception as exc:
        print(f"[SPL] review poll error: {exc}", flush=True)
        return True
    if outcome.action == "REVIEW" and outcome.reason == "REVIEW_HELD":
        return True
    print(f"[SPL] review resolved: {outcome.action} / {outcome.reason}", flush=True)
    session.close()
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Генератор событий SPL без демо-агентов")
    parser.add_argument("--profile", default="vm-profile-analyst")
    parser.add_argument("--interval", type=float, default=5, help="пауза между запросами, сек")
    parser.add_argument("--once", action="store_true", help="пройти сценарии один раз")
    parser.add_argument("--no-review", action="store_true", help="не создавать REVIEW")
    args = parser.parse_args()

    pending = None
    while True:
        if pending is not None and not poll_review(pending):
            pending = None
        for scenario in SCENARIOS:
            if scenario.review:
                if args.no_review:
                    continue
                if pending is not None:
                    print("[SPL] REVIEW already pending - skipping new one", flush=True)
                    continue
            result = run_scenario(args, scenario)
            if result is not None:
                pending = result
            time.sleep(args.interval)
        if args.once:
            break
    if pending is not None:
        print(f"Pending operator review: {pending[1]}", flush=True)
    print("Generator finished.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
