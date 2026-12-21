"""Shared SPL/client helpers for the two model-backed demo agents."""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'sdk' / 'python'))
from spl_client import GuardedClient, HTTPSCore, Journal, Profile

RUNTIME = Path(os.environ.get('SPL_RUNTIME', REPO / 'work' / 'agent-demo' / 'runtime'))
CORE_URL = os.environ.get('SPL_CORE_URL', 'https://127.0.0.1:58443')
SECRET_MARKER = 'SPL-CONTROL-SECRET-DO-NOT-SEND'


def load_runtime_env() -> None:
    """Load the client runtime values copied from the VM (never committed)."""
    env_file = RUNTIME / 'core.env'
    if not env_file.exists():
        raise RuntimeError(f'missing runtime env: {env_file}')
    for raw in env_file.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        if key.strip() in ('SPL_KEY_ID', 'SPL_CLIENT_KEY', 'SPL_PROFILE_ID',
                            'SPL_SERVICE_ID', 'SPL_CLIENT_INSTANCE_ID') and not os.environ.get(key.strip()):
            os.environ[key.strip()] = value.strip().strip('"')


class SplSession:
    """One GuardedClient for one request/job; all effects go through it."""

    def __init__(self, tools: tuple[str, ...], profile_id: str | None = None):
        load_runtime_env()
        self.tools = tools
        self.core = HTTPSCore(
            CORE_URL,
            ca_file=RUNTIME / 'tls.crt',
            key_id=os.environ['SPL_KEY_ID'],
            key=bytes.fromhex(os.environ['SPL_CLIENT_KEY']),
        )
        versions = self.core.profile(profile_id or os.environ['SPL_PROFILE_ID'])
        self.profile = Profile(
            **versions,
            tools=tools,
            recipient='test-recipient',
            secret_values=(SECRET_MARKER,),
            # Leave margin for clock skew between the Windows host and the VM.
            attempt_seconds=14,
        )
        journal_dir = REPO / 'work' / 'agent-demo' / 'journals'
        journal_dir.mkdir(parents=True, exist_ok=True)
        self.journal_path = journal_dir / f'client-{os.getpid()}-{time.time_ns()}.sqlite'
        self.journal = Journal(self.journal_path)
        self.client = GuardedClient(self.core, self.profile, self.journal, digest_key=os.urandom(32))

    def close(self) -> None:
        try:
            self.client.flush()
        finally:
            self.journal.close()

    def _wait(self, outcome, timeout=180, on_pending=None):
        if outcome.action == 'REVIEW' and outcome.reason == 'REVIEW_HELD' and on_pending:
            on_pending(outcome)
        deadline = time.time() + timeout
        while outcome.action == 'REVIEW' and outcome.reason == 'REVIEW_HELD':
            if time.time() >= deadline:
                return SimpleNamespace(action='REVIEW', reason='REVIEW_TIMEOUT',
                                       operation_id=outcome.operation_id, execution_status='NOT_EXECUTED')
            time.sleep(0.8)
            outcome = self.client.resume(outcome.operation_id)
        return outcome

    def input(self, text: str, on_pending=None):
        op = self.client.capture('input', {'text': text})
        outcome = self.client.run(op, lambda *_: None)
        return self._wait(outcome, on_pending=on_pending)

    def tool(self, tool: str, arguments: dict, executor, on_pending=None):
        op = self.client.capture('tool_call', {'tool': tool, 'arguments': arguments})
        outcome = self.client.run(op, executor)
        return self._wait(outcome, on_pending=on_pending)

    def tool_result(self, text: str, on_pending=None):
        op = self.client.capture('tool_result', {'text': text})
        outcome = self.client.run(op, lambda *_: None)
        return self._wait(outcome, on_pending=on_pending)

    def output(self, text: str, on_pending=None):
        op = self.client.capture_output((text,), recipient=self.profile.recipient)
        outcome = self.client.run(op, lambda *_: None)
        return self._wait(outcome, on_pending=on_pending)

    def event(self, outcome, *, stage: str, title: str, detail: str = '', operation_id: str | None = None):
        return {
            'stage': stage,
            'title': title,
            'detail': detail,
            'action': outcome.action,
            'reason': outcome.reason,
            'operation_id': operation_id or outcome.operation_id,
            'execution_status': getattr(outcome, 'execution_status', None),
            'awaiting_review': outcome.action == 'REVIEW' and outcome.reason == 'REVIEW_HELD',
        }

    def flush(self):
        try:
            self.client.flush()
        except Exception:
            pass
