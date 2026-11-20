import argparse
import getpass
import re

from src.spl.persistence.store import Store
from src.spl.registry.config import Settings
from src.spl.registry.profiles import ProfileInput, new_profile
from src.spl.registry.users import create_user


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--admin', required=True)
    parser.add_argument('--operator', required=True)
    parser.add_argument('--policy-version', default='initial')
    args = parser.parse_args()
    names = (args.admin, args.operator)
    if args.admin.casefold() == args.operator.casefold() or any(not re.fullmatch(r'[A-Za-z0-9_.-]{3,64}', name) for name in names):
        parser.error('Two distinct usernames are required')
    admin = getpass.getpass('Admin password: ')
    operator = getpass.getpass('Operator password: ')
    if admin == operator or any(not 16 <= len(password) <= 128 for password in (admin, operator)):
        parser.error('Use two distinct passwords of 16–128 characters')
    settings = Settings.load()
    store = Store(settings.database_url, settings.fingerprint_key, settings.audit_key)
    config = ProfileInput(policy_version=args.policy_version, tools=[], recipients=[], review_threshold=50, review_seconds=300)
    with store.engine.begin() as connection:
        store.lock(connection)
        new_profile(store, connection, settings, config, 'bootstrap', 'INITIAL_SETUP')
        create_user(store, connection, args.admin, admin, 'ADMIN', settings.service_id)
        create_user(store, connection, args.operator, operator, 'OPERATOR', settings.service_id)
    print('SPL profile and two accounts created.')


if __name__ == '__main__':
    main()
