import argparse

from sqlalchemy import delete

from src.spl.ingestion.wire import Fault
from src.spl.persistence.store import Store, records
from src.spl.registry.config import Settings


def revoke_operator(store, settings, name):
    with store.engine.begin() as connection:
        store.lock(connection)
        row = store.get(connection, 'user', name)
        if not row or row.body['service_id'] != settings.service_id or row.body['role'] != 'OPERATOR':
            raise Fault(404, 'OPERATOR_NOT_FOUND')
        if row.body.get('disabled'):
            return False
        store.replace(connection, 'user', name, {**row.body, 'disabled': True})
        connection.execute(delete(records).where(records.c.kind == 'session', records.c.body['name'].as_string() == name))
        store.append(connection, 'OPERATOR_REVOKED', name, actor='maintenance')
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--revoke-operator', required=True)
    parser.add_argument('--apply', action='store_true', required=True)
    args = parser.parse_args()
    settings = Settings.load()
    store = Store(settings.database_url, settings.fingerprint_key, settings.audit_key)
    try:
        print('Operator revoked' if revoke_operator(store, settings, args.revoke_operator) else 'Already revoked')
    except Fault as error:
        parser.exit(1, error.code + '\n')


if __name__ == '__main__':
    main()
