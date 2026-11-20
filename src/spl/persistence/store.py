import hmac
import time

from sqlalchemy import BigInteger, Column, DateTime, Integer, MetaData, String, Table, create_engine, delete, func, select, text
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.engine import make_url

from src.spl.ingestion.wire import Fault, canonical, stamp

metadata = MetaData()
records = Table('spl_records', metadata, Column('kind', String(24), primary_key=True),
                Column('key', String(180), primary_key=True), Column('body', JSONB, nullable=False),
                Column('fingerprint', String(64), nullable=False),
                Column('created_at', DateTime(timezone=True), server_default=func.now(), nullable=False))
nonces = Table('spl_nonce', metadata, Column('nonce', String(32), primary_key=True),
               Column('expires', BigInteger, nullable=False))
audit = Table('spl_audit', metadata, Column('sequence', Integer, primary_key=True, autoincrement=False),
              Column('body', JSONB, nullable=False), Column('digest', String(64), nullable=False))


class Store:
    def __init__(self, url, fingerprint_key, audit_key):
        url = make_url(url)
        options = url.query.get('options', '') + ' -c statement_timeout=4000 -c lock_timeout=2000'
        self.engine = create_engine(url, pool_pre_ping=True, hide_parameters=True, pool_timeout=3,
                                    connect_args={'connect_timeout': 3, 'options': options})
        if self.engine.dialect.name != 'postgresql':
            raise ValueError('POSTGRES_REQUIRED')
        self.fingerprint_key = fingerprint_key
        self.audit_key = audit_key

    def lock(self, connection):
        connection.execute(text('SELECT pg_advisory_xact_lock(837423109)'))

    def consume_nonce(self, nonce, timestamp):
        with self.engine.begin() as connection:
            now = int(time.time())
            if abs(now - timestamp) > 30:
                raise Fault(401, 'AUTH_INVALID')
            connection.execute(delete(nonces).where(nonces.c.expires < now))
            result = connection.execute(insert(nonces).values(nonce=nonce, expires=timestamp + 30)
                                        .on_conflict_do_nothing().returning(nonces.c.nonce)).scalar()
            if result is None:
                raise Fault(409, 'NONCE_REPLAY')

    def fingerprint(self, body):
        return hmac.digest(self.fingerprint_key, canonical(body), 'sha256').hex()

    def get(self, connection, kind, key):
        return connection.execute(select(records.c.body, records.c.fingerprint)
                                  .where(records.c.kind == kind, records.c.key == key)).one_or_none()

    def prior(self, connection, kind, key, fingerprint):
        row = self.get(connection, kind, key)
        if row is None:
            return None
        if not hmac.compare_digest(row.fingerprint, fingerprint):
            raise Fault(409, 'ID_CONFLICT')
        return row.body

    def put(self, connection, kind, key, body, fingerprint=''):
        connection.execute(insert(records).values(kind=kind, key=key, body=body, fingerprint=fingerprint))

    def replace(self, connection, kind, key, body):
        connection.execute(records.update().where(records.c.kind == kind, records.c.key == key).values(body=body))

    def checked_head(self, connection):
        head = self.get(connection, 'control', 'audit_head')
        sequence, previous = 0, '0' * 64
        for row in connection.execute(select(audit).order_by(audit.c.sequence)):
            sequence += 1
            calculated = self.audit_digest(sequence, previous, row.body)
            if row.sequence != sequence or not hmac.compare_digest(row.digest, calculated):
                raise Fault(503, 'AUDIT_INTEGRITY')
            previous = row.digest
        if head is None and sequence or head is not None and head.body != {'sequence': sequence, 'digest': previous}:
            raise Fault(503, 'AUDIT_INTEGRITY')
        return sequence, previous

    def audit_digest(self, sequence, previous, body):
        return hmac.digest(self.audit_key, canonical([sequence, previous, body]), 'sha256').hex()

    def append(self, connection, event, reference, **details):
        sequence, previous = self.checked_head(connection)
        body = {'event': event, 'ref': reference, 'time': stamp(time.time()), **details}
        digest = self.audit_digest(sequence + 1, previous, body)
        connection.execute(insert(audit).values(sequence=sequence + 1, body=body, digest=digest))
        head = {'sequence': sequence + 1, 'digest': digest}
        if sequence:
            self.replace(connection, 'control', 'audit_head', head)
        else:
            self.put(connection, 'control', 'audit_head', head)
