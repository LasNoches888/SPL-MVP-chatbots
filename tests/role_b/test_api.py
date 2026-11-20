import concurrent.futures
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest
import uvicorn
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'sdk/python'))
from spl_client import GuardedClient, HTTPSCore, Journal, Profile
from spl_client.protocol import SafetyError, canonical, stamp
from spl_client.transport import response_signature, signature

from src.spl.api.app import create_app
from src.spl.ingestion.policy import Assessment, Signal
from src.spl.ingestion.wire import Fault, decode
from src.spl.persistence.retention import purge_unlinked
from src.spl.persistence.store import records
from src.spl.registry.access import revoke_operator
from src.spl.registry.config import Settings
from src.spl.registry.profiles import ProfileInput, new_profile
from src.spl.registry.users import create_user


class TestPolicy:
    __test__ = False
    allowed = True

    def ready(self):
        return True

    def precheck(self, request, profile):
        return self.allowed

    def evaluate(self, request, profile):
        return [Signal(detector='test', status='OK', score=42)]

    def decide(self, request, profile, signals):
        return Assessment(action='REVIEW', risk_score=42, reasons=['TEST_REVIEW'], detector_signals=signals,
                          model_versions={'test': 'fixture'})

    def revalidate(self, request, profile, signals):
        return Assessment(action='ALLOW', risk_score=12, reasons=['TEST_ALLOWED'], detector_signals=signals,
                          model_versions={'test': 'fixture'})


@pytest.fixture
def setup(monkeypatch):
    base = os.environ.get('SPL_TEST_DATABASE_URL')
    if not base:
        pytest.skip('SPL_TEST_DATABASE_URL is not set')
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    engine = create_engine(base)
    namespace = 'spl_test_' + uuid.uuid4().hex
    with engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA {namespace}'))
    scoped = make_url(base).update_query_dict({'options': f'-csearch_path={namespace}'})
    monkeypatch.setenv('SPL_DATABASE_URL', scoped.render_as_string(hide_password=False))
    command.upgrade(Config('alembic.ini'), 'head')
    settings = Settings(scoped, 'credential', *(secrets.token_bytes(32) for _ in range(3)), 'service', 'client', 'profile')
    policy = TestPolicy()
    app = create_app(settings, policy)
    store = app.state.service.store
    passwords = {name: secrets.token_urlsafe(24) for name in ('admin', 'operator')}
    try:
        with store.engine.begin() as connection:
            store.lock(connection)
            profile = new_profile(store, connection, settings,
                                  ProfileInput(policy_version='p1', tools=[], recipients=[], review_threshold=50, review_seconds=80),
                                  'bootstrap', 'TEST')
            for user, password in passwords.items():
                create_user(store, connection, user, password, user.upper(), settings.service_id)
        yield app, settings, profile, passwords
    finally:
        store.engine.dispose()
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA {namespace} CASCADE'))
        engine.dispose()


def wire(client, settings, method, path, body=None, *, nonce=None, skew=0, key=None, key_id=None):
    raw = body if isinstance(body, bytes) else canonical(body) if body is not None else b''
    nonce = nonce or uuid.uuid4().hex
    timestamp = str(int(time.time()) + skew)
    headers = {'X-SPL-Key-Id': key_id or settings.key_id, 'X-SPL-Timestamp': timestamp, 'X-SPL-Nonce': nonce,
               'X-SPL-Signature': signature(key or settings.client_key, method, path, timestamp, nonce, raw)}
    response = client.request(method, path, content=raw, headers=headers)
    if response.is_success:
        assert response.headers['X-SPL-Response-Signature'] == response_signature(settings.client_key, nonce, response.content)
    return response


def scope(profile):
    return {key: profile[key] for key in ('service_id', 'client_instance_id', 'profile_id', 'profile_version', 'policy_version')}


def attempt(profile):
    now = time.time()
    operation = uuid.uuid4().hex
    return {**scope(profile), 'schema_version': '1.0', 'message_type': 'DECISION_REQUEST', 'timestamp': stamp(now),
            'event_id': uuid.uuid4().hex, 'correlation_id': operation, 'operation_id': operation,
            'operation_revision': 1, 'data_mode': 'MINIMIZED', 'parameters_digest': 'a' * 64, 'operation_type': 'input',
            'phase': 'before', 'event_type': 'input', 'delivery_mode': 'sync', 'criticality': 'CRITICAL',
            'sensitivity': 'SYNTHETIC', 'payload_redacted': {'text': 'not stored'}, 'metadata': {},
            'attempt_id': uuid.uuid4().hex, 'deadline_at': stamp(now + 12), 'operation_expires_at': stamp(now + 80)}


def web(app):
    return TestClient(app, base_url='https://localhost', follow_redirects=False)


def test_signed_quota_and_retry_after(setup, monkeypatch):
    from src.spl.api.security import RateLimit

    _, settings, _, _ = setup
    # Hold the test window fixed without changing the event loop's clock.
    quota = RateLimit(1, 60)
    monkeypatch.setattr('src.spl.api.app.RateLimit', lambda n, t: quota if n == 240 else RateLimit(n, t))
    monkeypatch.setattr('src.spl.api.security.time', SimpleNamespace(time=time.time, monotonic=lambda: 127.4))
    app = create_app(settings, TestPolicy())
    with web(app) as client:
        path = '/v1/profiles/' + settings.profile_id
        first = wire(client, settings, 'GET', path)
        assert first.status_code == 200
        assert first.headers['RateLimit-Remaining'] == '0'
        assert first.headers['RateLimit-Reset'] == '53'
        refused = wire(client, settings, 'GET', path)
        assert refused.status_code == 429
        assert refused.json() == {'code': 'RATE_LIMIT'}
        assert refused.headers['Retry-After'] == '53'


def token(response):
    return re.search(r'name="csrf" value="([^\"]+)', response.text).group(1)


def sign_in(client, name, password):
    response = client.post('/login', data={'name': name, 'password': password, 'csrf': token(client.get('/login'))})
    assert response.status_code == 303, response.text
    return token(client.get('/desk/overview'))


@pytest.mark.parametrize('raw,code', [(b'{"a":1,"a":2}', 'JSON_DUPLICATE_KEY'), (b'{"a":0.5}', 'JSON_NUMBER_UNSUPPORTED'),
                         (b'{"a":NaN}', 'JSON_NUMBER_UNSUPPORTED'), (b'{"a":"\xff"}', 'JSON_INVALID'),
                         (b'{"a":' + b'[' * 18 + b'0' + b']' * 18 + b'}', 'JSON_DEPTH'),
                         (b' ' * (256 * 1024 + 1), 'MESSAGE_SIZE'), (b'{"payload_context":{}}', 'CONTEXT_UNSUPPORTED')],
                         ids=['duplicate', 'float', 'nan', 'utf8', 'depth', 'size', 'context'])
def test_parser(raw, code):
    with pytest.raises(Fault, match=code):
        decode(raw)


def test_auth_profile_and_replay(setup):
    app, settings, profile, _ = setup
    path = '/v1/profiles/profile'
    with web(app) as client:
        assert wire(client, settings, 'GET', path, skew=60).status_code == 401
        assert wire(client, settings, 'GET', path, key_id='other').status_code == 401
        assert wire(client, settings, 'GET', path, key=b'not the key').status_code == 401
        nonce = uuid.uuid4().hex
        assert wire(client, settings, 'GET', path, nonce=nonce).json() == scope(profile)
        assert wire(client, settings, 'GET', path, nonce=nonce).status_code == 409
        assert client.get(path + '/').status_code == 404
    assert TestClient(app).get(path).status_code == 403


def test_attempt_conflict_and_no_raw_data(setup):
    app, settings, profile, _ = setup
    request = attempt(profile)
    with web(app) as client:
        assert wire(client, settings, 'POST', '/v1/decisions', {**request, 'service_id': 'other'}).status_code == 403
        assert wire(client, settings, 'POST', '/v1/decisions', {**request, 'schema_version': '2'}).status_code == 422
        app.state.service.policy = None
        with concurrent.futures.ThreadPoolExecutor() as pool:
            results = list(pool.map(lambda _: wire(client, settings, 'POST', '/v1/decisions', request).json(), range(2)))
        assert results[0] == results[1]
        assert results[0]['reasons'] == ['POLICY_UNAVAILABLE']
        assert wire(client, settings, 'POST', '/v1/decisions', {**request, 'payload_redacted': {'different': 1}}).status_code == 409
        assert client.get('/health/ready').status_code == 503
    with app.state.service.store.engine.connect() as connection:
        assert connection.execute(select(func.count()).select_from(records).where(records.c.kind == 'attempt')).scalar_one() == 1
        assert 'not stored' not in str(connection.execute(select(records.c.body)).all())


def test_attempt_deadline_is_bounded_by_server_receipt(setup):
    app, settings, profile, _ = setup
    with web(app) as client:
        body = attempt(profile)
        now = time.time()
        too_long = {**body, 'timestamp': stamp(now + 0.5), 'deadline_at': stamp(now + 15.5)}
        assert wire(client, settings, 'POST', '/v1/decisions', too_long).json() == {'code': 'DEADLINE_INVALID'}
        slightly_delayed_sdk = {**body, 'timestamp': stamp(now - 0.05), 'deadline_at': stamp(now + 14.99)}
        assert wire(client, settings, 'POST', '/v1/decisions', slightly_delayed_sdk).status_code == 200


def test_review_race_and_revalidation(setup):
    app, settings, profile, passwords = setup
    original = attempt(profile)
    with web(app) as client, web(app) as admin:
        decision = wire(client, settings, 'POST', '/v1/decisions', original).json()
        path = '/v1/reviews/' + decision['review_id']
        payload = {'expected_version': 1, 'outcome': 'APPROVE', 'reason': 'VERIFIED'}
        assert wire(client, settings, 'POST', path + '/commands', payload).status_code == 401
        assert admin.post(path + '/commands', json=payload, headers={'X-SPL-CSRF': sign_in(admin, 'admin', passwords['admin'])}).status_code == 403
        csrf = sign_in(client, 'operator', passwords['operator'])
        assert client.post(path + '/commands', json=payload).status_code == 403
        with concurrent.futures.ThreadPoolExecutor() as pool:
            statuses = list(pool.map(lambda _: client.post(path + '/commands', json=payload, headers={'X-SPL-CSRF': csrf}).status_code, range(2)))
        assert sorted(statuses) == [200, 409]
        assert wire(client, settings, 'GET', path).json()['state'] == 'APPROVED_PENDING_VALIDATION'
        followup = {**attempt(profile), **{key: original[key] for key in ('operation_id', 'operation_expires_at', 'parameters_digest')},
                    'review_id': decision['review_id'], 'snapshot_retained': True}
        assert wire(client, settings, 'POST', '/v1/decisions', {**followup, 'parameters_digest': 'b' * 64}).status_code == 409
        result = wire(client, settings, 'POST', '/v1/decisions', followup).json()
        assert result['action'] == 'ALLOW' and result['decision_id'] != decision['decision_id']
        assert wire(client, settings, 'GET', path).json()['state'] == 'RESOLVED'


def test_overview_groups_receipts_once_and_scopes_periods_and_history(setup):
    from src.spl.persistence.store import records
    from src.spl.web.read_models import overview

    app, _, profile, passwords = setup
    store = app.state.service.store
    with store.engine.begin() as connection:
        def add(kind, key, body, age=0):
            connection.execute(records.insert().values(kind=kind, key=key, body=body, fingerprint='',
                                                        created_at=datetime.now(UTC) - timedelta(hours=age)))

        add('profile', 'foreign', {**profile, 'profile_version': 'foreign', 'service_id': 'other'})
        add('event', 'other-event', {'kind': 'DECISION_REQUEST', 'profile_version': 'foreign'})
        for key, action, age in [('one', 'ALLOW', 1), ('two', 'ALLOW', 2), ('three', 'REVIEW', 4),
                                 ('four', 'BLOCK', 30), ('five', 'ALLOW', 180)]:
            add('attempt', key, {'service_id': profile['service_id'], 'action': action, 'decision_id': key}, age)
        add('attempt', 'foreign', {'service_id': 'other', 'action': 'ALLOW', 'decision_id': 'foreign'})
        for key in ('one', 'one', 'foreign', 'three'):
            add('event', uuid.uuid4().hex, {'kind': 'RESULT', 'decision_id': key, 'execution_status': 'SUCCEEDED'})
        for hours, size, blocked in [(24, 96, 0), (168, 168, 1)]:
            groups, trend = overview(connection, hours, profile['service_id'])
            assert groups['ack'] == {'total': 2, 'received': 1, 'succeeded': 1, 'unknown': 0}
            assert groups['action'] == {'ALLOW': 2, 'REVIEW': 1, 'BLOCK': blocked}
            assert len(trend['series']) == size
            assert sum(n for _, n in trend['series']) == 3 + blocked
            assert groups['recent'] == []
    with web(app) as client:
        sign_in(client, 'operator', passwords['operator'])
        assert 'other-event' not in client.get('/desk/events').text
        assert client.get('/desk/events/other-event').status_code == 404


def test_result_and_retention(setup):
    app, settings, profile, passwords = setup
    store = app.state.service.store
    with web(app) as client:
        body = attempt(profile)
        decision = wire(client, settings, 'POST', '/v1/decisions', body).json()
        event = {**scope(profile), 'schema_version': '1.0', 'message_type': 'DECISION_RESULT', 'event_id': 'result-1',
                 'correlation_id': body['correlation_id'], 'operation_id': body['operation_id'], 'operation_revision': 1,
                 'decision_id': decision['decision_id'], 'execution_status': 'NOT_EXECUTED', 'enforcement_status': 'APPLIED',
                 'applied_at': stamp(), 'reason_code': 'REVIEW_HELD'}
        result_path = '/v1/operations/' + body['operation_id'] + '/result'
        for _ in range(2):
            assert wire(client, settings, 'POST', result_path, event).json() == {'durable': True, 'event_id': 'result-1'}
        event_body = {**scope(profile), 'schema_version': '1.0', 'message_type': 'HEARTBEAT', 'event_id': 'heartbeat-1',
                      'correlation_id': 'heartbeat', 'timestamp': stamp(), 'payload_redacted': {}, 'metadata': {'messages': 1}}
        assert wire(client, settings, 'POST', '/v1/heartbeats', event_body).status_code == 200
        assert wire(client, settings, 'POST', '/v1/heartbeats', {**event_body, 'metadata': {}}).status_code == 409
        csrf = sign_in(client, 'operator', passwords['operator'])
        assert 'NOT_EXECUTED' in client.get('/desk/events/' + body['event_id']).text
        assert 'На связи' in client.get('/desk/overview').text
        filtered = client.get('/desk/events', params={'action': 'REVIEW', 'identifier': body['operation_id'],
                                                    'sort': 'oldest', 'hours': 168})
        assert filtered.status_code == 200 and body['event_id'] in filtered.text and 'result-1' in filtered.text
        assert 'heartbeat-1' not in filtered.text
        assert 'Нет подходящих записей' in client.get('/desk/events?action=ALLOW').text
        assert client.get('/desk/events?identifier=%3Cscript%3E').status_code == 422
        assert 'Не измерено' in client.get('/desk/health').text
        assert client.post('/desk/logout', data={'csrf': csrf}).status_code == 303
        assert client.get('/desk/overview').status_code == 303
    with store.engine.begin() as connection:
        connection.execute(records.update().where(records.c.kind == 'event').values(created_at=datetime.now(UTC) - timedelta(days=8)))
    assert purge_unlinked(store) == 1
    assert purge_unlinked(store, True) == 1
    with store.engine.connect() as connection:
        assert store.get(connection, 'event', 'result-1')
        assert store.get(connection, 'event', body['event_id'])


@pytest.mark.parametrize('change,code', [('revoke', 'REVIEW_NOT_VALID'), ('profile', 'PROFILE_STALE')])
def test_approval_is_rechecked_before_committing_grant(setup, monkeypatch, change, code):
    app, settings, profile, passwords = setup
    service = app.state.service
    with web(app) as client:
        original = attempt(profile)
        review_id = wire(client, settings, 'POST', '/v1/decisions', original).json()['review_id']
        path = f'/v1/reviews/{review_id}'
        command = {'expected_version': 1, 'outcome': 'APPROVE', 'reason': 'VERIFIED'}
        csrf = sign_in(client, 'operator', passwords['operator'])
        assert client.post(path + '/commands', headers={'X-SPL-CSRF': csrf}, json=command).status_code == 200
        followup = {**original, 'attempt_id': uuid.uuid4().hex, 'event_id': uuid.uuid4().hex,
                    'review_id': review_id, 'snapshot_retained': True}
        revalidate = service.policy.revalidate

        def change_during_revalidation(*args):
            decision = revalidate(*args)
            if change == 'revoke':
                revoke_operator(service.store, settings, 'operator')
            else:
                updated = ProfileInput(policy_version='p2', tools=[], recipients=[], review_threshold=50, review_seconds=80)
                with service.store.engine.begin() as connection:
                    service.store.lock(connection)
                    new_profile(service.store, connection, settings, updated, 'admin', 'TEST', expected=profile['profile_version'])
            return decision

        monkeypatch.setattr(service.policy, 'revalidate', change_during_revalidation)
        response = wire(client, settings, 'POST', '/v1/decisions', followup)
        assert response.status_code == 409 and response.json()['code'] == code
        assert wire(client, settings, 'GET', path).json()['state'] == 'CANCELLED'
    with service.store.engine.connect() as connection:
        assert service.store.get(connection, 'attempt', followup['attempt_id']) is None


def test_review_lifecycle_and_revocation(setup):
    app, settings, profile, passwords = setup
    service = app.state.service
    with web(app) as client:
        originals = [attempt(profile) for _ in range(4)]
        ids = [wire(client, settings, 'POST', '/v1/decisions', body).json()['review_id'] for body in originals]
        csrf = sign_in(client, 'operator', passwords['operator'])
        def command(review_id, outcome):
            return client.post(f'/v1/reviews/{review_id}/commands', headers={'X-SPL-CSRF': csrf},
                               json={'expected_version': 1, 'outcome': outcome, 'reason': 'VERIFIED'})
        assert command(ids[0], 'REJECT').json()['state'] == 'REJECTED'
        assert command(ids[1], 'APPROVE').status_code == 200
        assert revoke_operator(service.store, settings, 'operator')
        assert command(ids[2], 'APPROVE').status_code == 401
        cancellation = {**scope(profile), 'schema_version': '1.0', 'message_type': 'ERROR', 'event_id': 'cancel-event',
                        'timestamp': stamp(), 'correlation_id': originals[2]['correlation_id'],
                        'operation_id': originals[2]['operation_id'], 'operation_revision': 1,
                        'error_code': 'TASK_CANCELLED', 'retryable': False, 'payload_redacted': {}, 'metadata': {}}
        assert wire(client, settings, 'POST', '/v1/events', cancellation).status_code == 200
        with service.store.engine.begin() as connection:
            row = service.store.get(connection, 'review', ids[3])
            service.store.replace(connection, 'review', ids[3], {**row.body, 'expires_at': stamp(time.time() - 1)})
        assert service.sweep_reviews() in (0, 1, 2)
        expected = ['REJECTED', 'CANCELLED', 'CANCELLED', 'EXPIRED']
        with service.store.engine.connect() as connection:
            assert [service.store.get(connection, 'review', key).body['state'] for key in ids] == expected
        assert service.sweep_reviews() == 0


def test_audit_failure_rolls_back_grant(setup, monkeypatch):
    app, settings, profile, passwords = setup
    store = app.state.service.store
    original = attempt(profile)
    with web(app) as client:
        review = wire(client, settings, 'POST', '/v1/decisions', original).json()
        csrf = sign_in(client, 'operator', passwords['operator'])
        command_path = '/v1/reviews/' + review['review_id'] + '/commands'
        assert client.post(command_path, json={'expected_version': 1, 'outcome': 'APPROVE', 'reason': 'VERIFIED'},
                           headers={'X-SPL-CSRF': csrf}).status_code == 200
        followup = {**attempt(profile), **{key: original[key] for key in ('operation_id', 'operation_expires_at', 'parameters_digest')},
                    'review_id': review['review_id'], 'snapshot_retained': True}

        def fail(*args, **kwargs):
            raise Fault(503, 'AUDIT_TEST_FAILURE')

        monkeypatch.setattr(store, 'append', fail)
        assert wire(client, settings, 'POST', '/v1/decisions', followup).status_code == 503
    with store.engine.connect() as connection:
        assert store.get(connection, 'attempt', followup['attempt_id']) is None
        assert store.get(connection, 'review', review['review_id']).body['state'] == 'APPROVED_PENDING_VALIDATION'
    with store.engine.begin() as connection:
        store.replace(connection, 'control', 'audit_head', {'bad': 'anchor'})
    assert web(app).get('/health/ready').json()['audit'] == 'UNAVAILABLE'


def test_profile_permissions_and_immutable_history(setup):
    app, settings, profile, passwords = setup
    store = app.state.service.store
    with web(app) as admin, web(app) as operator:
        form = {'version': profile['profile_version'], 'confirm': 'yes', 'reason': 'MAINTENANCE',
                'policy_version': 'p2', 'review_threshold': '60', 'review_seconds': '40'}
        operator_csrf = sign_in(operator, 'operator', passwords['operator'])
        assert operator.post('/desk/profile', data={**form, 'csrf': operator_csrf}).status_code == 403
        admin_csrf = sign_in(admin, 'admin', passwords['admin'])
        assert admin.post('/desk/profile', data={**form, 'csrf': admin_csrf}).status_code == 303
        assert wire(admin, settings, 'GET', '/v1/profiles/profile').json()['policy_version'] == 'p2'
        assert admin.post('/desk/profile', data={**form, 'csrf': admin_csrf}).status_code == 409
        assert '&lt;script&gt;' not in admin.get('/desk/events?filter_value=%3Cscript%3E').text
    with store.engine.connect() as connection:
        assert store.get(connection, 'profile', profile['profile_version']).body == profile
    from sqlalchemy.exc import DBAPIError
    with pytest.raises(DBAPIError), store.engine.begin() as connection:
        store.replace(connection, 'profile', profile['profile_version'], {'modified': True})


def test_review_desk_scope_version_and_expiry(setup):
    app, settings, profile, passwords = setup
    with web(app) as client:
        body = attempt(profile)
        review_id = wire(client, settings, 'POST', '/v1/decisions', body).json()['review_id']
        path = f'/desk/reviews/{review_id}'
        anonymous = client.get(path)
        assert anonymous.status_code == 401
        assert review_id not in anonymous.text
        csrf = sign_in(client, 'operator', passwords['operator'])
        page = client.get(path)
        assert page.status_code == 200
        assert 'ACK' in page.text and 'Не получен' in page.text
        assert 'TEST_REVIEW' in page.text and 'not stored' not in page.text
        assert page.text.count('name="outcome"') == 2
        command = {'review_id': review_id, 'version': 2, 'csrf': csrf,
                   'confirm': 'yes', 'outcome': 'APPROVE', 'reason': 'VERIFIED'}
        assert client.post('/desk/reviews', data=command).status_code == 409
        store = app.state.service.store
        with store.engine.begin() as connection:
            row = store.get(connection, 'review', review_id)
            store.replace(connection, 'review', review_id, {**row.body, 'expires_at': stamp(time.time() - 1)})
        expired = client.get(path)
        assert 'Срок истёк' in expired.text and 'name="outcome"' not in expired.text
        assert client.post('/desk/reviews', data={**command, 'version': 1}).status_code == 409


def test_real_c_sdk_over_tls(setup, tmp_path):
    app, settings, profile, passwords = setup
    openssl = os.environ.get('SPL_TEST_OPENSSL') or shutil.which('openssl')
    if not openssl:
        pytest.skip('OpenSSL command is not available')
    certificate, key = tmp_path / 'cert.pem', tmp_path / 'key.pem'
    subprocess.run([openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj',
                    '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost', '-keyout', str(key),
                    '-out', str(certificate)], check=True, capture_output=True)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, ssl_certfile=str(certificate), ssl_keyfile=str(key),
                                               log_level='error', access_log=False, ws='none'))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            endpoint = f'https://localhost:{port}'
            core = HTTPSCore(endpoint, ca_file=certificate, key_id=settings.key_id, key=settings.client_key)
            assert core.profile('profile') == scope(profile)
            wrong = HTTPSCore(endpoint, ca_file=certificate, key_id=settings.key_id, key=secrets.token_bytes(32))
            with pytest.raises(SafetyError, match='CORE_REJECTED'):
                wrong.profile('profile')
            journal = Journal(tmp_path / 'client.sqlite3')
            guarded = GuardedClient(core, Profile(**scope(profile)), journal, digest_key=secrets.token_bytes(32))
            operation = guarded.capture('input', {'text': 'synthetic'})
            effects = []
            outcome = guarded.run(operation, lambda values, operation_id, revision: effects.append(
                (values, operation_id, revision)))
            assert outcome.action == 'REVIEW', outcome
            assert effects == []
            with web(app) as operator:
                csrf = sign_in(operator, 'operator', passwords['operator'])
                _, _, review_id, _ = guarded.pending[operation.operation_id]
                assert operator.post(f'/v1/reviews/{review_id}/commands', headers={'X-SPL-CSRF': csrf},
                                     json={'expected_version': 1, 'outcome': 'APPROVE', 'reason': 'VERIFIED'}).status_code == 200
            time.sleep(16)
            assert guarded.resume(operation.operation_id).execution_status == 'SUCCEEDED'
            assert len(effects) == 1
            guarded.flush()
            assert not journal.pending_results(guarded.scope)
            journal.close()
            if os.environ.get('SPL_BROWSER_SMOKE') == '1':
                with web(app) as fixture:
                    pending = wire(fixture, settings, 'POST', '/v1/decisions', attempt(profile)).json()['review_id']
                subprocess.run(['node', 'tests/role_b/browser_smoke.cjs', endpoint, pending, review_id],
                               input=passwords['operator'], text=True, check=True, timeout=60)
        finally:
            server.should_exit = True
            thread.join(timeout=10)
