"""Clients and independent effect receipts for integrated VM checks."""

import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import mkdtemp

from spl_client import GuardedClient, HTTPSCore, Journal, Profile
from spl_client.protocol import canonical


class TracedCore:
    def __init__(self, core):
        self.core = core
        self.decision = None

    def decide(self, request):
        self.decision = None
        self.decision = self.core.decide(request)
        return self.decision

    def __getattr__(self, name):
        return getattr(self.core, name)


def load_corpus(path, minimum):
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
    if any(not isinstance(row, dict) or not {'operation_type', 'parameters'} <= row.keys() for row in rows):
        raise ValueError('Each row needs operation_type and parameters')
    operations = {canonical([row['operation_type'], row['parameters']]) for row in rows}
    if len(rows) < minimum or len(operations) != len(rows):
        raise ValueError(f'Use at least {minimum} distinct operations')
    return rows


def measure_operation(client, row, pace_seconds):
    client.core.decision = None
    started = time.perf_counter()
    operation = client.capture(row['operation_type'], row['parameters'])
    result = client.run(operation, lambda *_: None)
    elapsed = time.perf_counter() - started
    if result.action == 'REVIEW':
        client.cancel(operation.operation_id)
    if result.action != 'ALLOW':
        client.flush()
    time.sleep(max(0, pace_seconds - (time.perf_counter() - started)))
    return operation, result, elapsed


@contextmanager
def vm_client():
    runtime = Path(os.environ.get('SPL_RUNTIME', '/runtime'))
    core = HTTPSCore(os.environ.get('SPL_CORE_URL', 'https://127.0.0.1:58443'), ca_file=runtime / 'tls.crt',
                     key_id=os.environ['SPL_KEY_ID'], key=bytes.fromhex(os.environ['SPL_CLIENT_KEY']))
    versions = core.profile(os.environ['SPL_PROFILE_ID'])
    profile = Profile(**versions, secret_values=('SPL-CONTROL-SECRET-DO-NOT-SEND',))
    directory = Path(mkdtemp(prefix='spl-acceptance-', dir=os.environ.get('SPL_JOURNAL_DIR')))
    path = directory / 'client.sqlite'
    journal = Journal(path)
    try:
        client = GuardedClient(TracedCore(core), profile, journal, digest_key=os.urandom(32))
        try:
            yield client
        finally:
            for operation_id in list(client.pending):
                client.cancel(operation_id)
            # Each flush has a bounded batch size. Never discard deferred ACKs.
            previous = journal.unconfirmed_count()
            while previous:
                client.flush()
                left = journal.unconfirmed_count()
                if left >= previous:
                    raise RuntimeError(f'{left} unconfirmed SDK records retained in {path}')
                previous = left
    finally:
        journal.close()
    path.unlink()
    directory.rmdir()


class EffectReceiver:
    def __init__(self, core):
        self.core = core

    @classmethod
    def from_environment(cls):
        runtime = Path(os.environ.get('SPL_RECEIVER_RUNTIME', '/receiver'))
        return cls(HTTPSCore(os.environ.get('SPL_RECEIVER_URL', 'https://127.0.0.1:58444'),
                             ca_file=runtime / 'tls.crt', key_id='demo-client-key',
                             key=(runtime / 'client.key').read_bytes()))

    def record(self, parameters, operation_id, revision):
        return self.core.call('POST', '/v1/effects', {
            'recipient': 'test-recipient', 'text': 'SPL acceptance marker',
            'operation_id': operation_id, 'operation_revision': revision,
        })

    def recorded(self, operation_ids):
        rows = self.core.call('GET', '/v1/effects')['effects']
        return {(row['operation_id'], row['operation_revision']) for row in rows
                if row['operation_id'] in operation_ids}
