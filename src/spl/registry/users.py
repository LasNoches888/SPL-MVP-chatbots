import hashlib
import hmac
import secrets
import time

from sqlalchemy import delete

from src.spl.ingestion.wire import Fault
from src.spl.persistence.store import records

COOKIE = '__Host-spl'
LOGIN_CSRF = '__Host-spl-login'
LIFETIME = 1800


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=256 * 1024**2).hex()


def create_user(store, connection, name, password, role, service):
    if not 16 <= len(password) <= 128 or role not in ('ADMIN', 'OPERATOR'):
        raise ValueError('USER_CONFIG_INVALID')
    salt = secrets.token_bytes(16)
    store.put(connection, 'user', name, {'salt': salt.hex(), 'hash': password_hash(password, salt),
                                         'role': role, 'service_id': service})


def session_key(token):
    return hashlib.sha256(token.encode()).hexdigest()


def login(store, name, password, service, old_token):
    with store.engine.connect() as connection:
        row = store.get(connection, 'user', name)
    user = row.body if row else {'salt': '00' * 16, 'hash': '00' * 64, 'service_id': ''}
    candidate = password_hash(password, bytes.fromhex(user['salt'])) if len(password) <= 128 else ''
    if not hmac.compare_digest(candidate, user['hash']) or user['service_id'] != service or user.get('disabled'):
        with store.engine.begin() as connection:
            store.lock(connection)
            store.append(connection, 'LOGIN_FAILED', service)
        raise Fault(401, 'LOGIN_FAILED')
    token = secrets.token_urlsafe(32)
    with store.engine.begin() as connection:
        store.lock(connection)
        current = store.get(connection, 'user', name)
        if current is None or current.body != user:
            raise Fault(401, 'LOGIN_FAILED')
        if old_token:
            logout(store, connection, old_token)
        connection.execute(delete(records).where(records.c.kind == 'session',
                           records.c.body['expires'].as_integer() <= int(time.time())))
        store.put(connection, 'session', session_key(token), {'name': name, 'role': user['role'],
                  'service_id': service, 'csrf': secrets.token_urlsafe(32), 'expires': int(time.time()) + LIFETIME})
    return token


def session(store, token, settings):
    if not token or len(token) != 43 or not token.isascii():
        raise Fault(401, 'LOGIN_REQUIRED')
    with store.engine.connect() as connection:
        row = store.get(connection, 'session', session_key(token))
        account = store.get(connection, 'user', row.body['name']) if row else None
    if not row or row.body['expires'] <= time.time() or row.body['service_id'] != settings.service_id:
        raise Fault(401, 'LOGIN_REQUIRED')
    if (not account or account.body.get('disabled') or account.body['role'] != row.body['role']
            or account.body['service_id'] != settings.service_id):
        raise Fault(401, 'LOGIN_REQUIRED')
    return row.body


def logout(store, connection, token):
    connection.execute(delete(records).where(records.c.kind == 'session', records.c.key == session_key(token)))


def csrf(expected, supplied):
    if not supplied or not supplied.isascii() or not hmac.compare_digest(expected, supplied):
        raise Fault(403, 'CSRF_INVALID')


def require_role(store, user, role):
    if user['role'] != role:
        with store.engine.begin() as connection:
            store.lock(connection)
            store.append(connection, 'ADMIN_CHANGE_DENIED', user['service_id'], actor=user['name'])
        raise Fault(403, 'ROLE_DENIED')
