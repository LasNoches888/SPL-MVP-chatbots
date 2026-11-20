import argparse
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select

from src.spl.persistence.store import Store, records
from src.spl.registry.config import Settings


def purge_unlinked(store, apply=False):
    cutoff = datetime.now(UTC) - timedelta(days=7)
    filters = (records.c.kind == 'event', records.c.body['kind'].as_string().in_(('EVENT', 'HEARTBEAT')),
               records.c.body['operation_id'].as_string().is_(None), records.c.created_at < cutoff)
    with store.engine.begin() as connection:
        store.lock(connection)
        count = connection.execute(select(func.count()).select_from(records).where(*filters)).scalar_one()
        if apply and count:
            connection.execute(delete(records).where(*filters))
            store.append(connection, 'RETENTION', 'UNLINKED_EVENTS', count=count)
    return count


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    settings = Settings.load()
    store = Store(settings.database_url, settings.fingerprint_key, settings.audit_key)
    count = purge_unlinked(store, args.apply)
    print(f'{"Deleted" if args.apply else "Eligible"}: {count} unlinked events')


if __name__ == '__main__':
    main()
