"""Register the VM profile after migrating PostgreSQL."""

import argparse
import json
import os
import secrets
from pathlib import Path

from deploy.vm.runtime_config import activate_pending, load_bootstrap_config, write_config
from src.spl.persistence.store import Store
from src.spl.registry.config import Settings
from src.spl.registry.profiles import ProfileInput, current, new_profile
from src.spl.registry.users import create_user, password_hash


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--recover-initial-accounts', action='store_true')
    parser.add_argument('--runtime-dir', type=Path, default=Path('/bootstrap'))
    parser.add_argument('--models-dir', type=Path, default=Path('/models'))
    args = parser.parse_args()
    os.umask(0o077)
    runtime = args.runtime_dir
    config_path = runtime / 'config.json'
    settings = Settings.load()
    store = Store(settings.database_url, settings.fingerprint_key, settings.audit_key)
    account_path = runtime / 'accounts.json'
    profile_input = ProfileInput(policy_version='vm-v1', tools=['read_fixture', 'send_test_message'],
                                 recipients=['test-recipient'], review_threshold=50, review_seconds=90)
    with store.engine.begin() as connection:
        store.lock(connection)
        active = store.get(connection, 'control', 'active_profile')
        profile = (store.get(connection, 'profile', active.body['profile_version']).body if active else
                   new_profile(store, connection, settings, profile_input, 'bootstrap', 'INITIAL_SETUP'))
        activate_pending(config_path, profile['profile_version'])
        config = load_bootstrap_config(config_path, args.models_dir.resolve())
        if (config['review_at'] != profile['review_threshold']
                or any(key in config and config[key] != profile[key] for key in ('profile_version', 'policy_version'))):
            raise RuntimeError('Runtime configuration does not match the active database profile')
        if account_path.exists():
            if args.recover_initial_accounts:
                parser.error('Recovery requires missing local account credentials')
            credentials = json.loads(account_path.read_text())
        else:
            credentials = {role: secrets.token_urlsafe(24) for role in ('admin', 'operator')}
            with account_path.open('x') as file:
                json.dump(credentials, file)
        for role, password in credentials.items():
            name = f'spl-{role}'
            user = store.get(connection, 'user', name)
            if user is None:
                create_user(store, connection, name, password, role.upper(), settings.service_id)
            elif password_hash(password, bytes.fromhex(user.body['salt'])) != user.body['hash']:
                if not args.recover_initial_accounts or user.body['service_id'] != settings.service_id:
                    raise RuntimeError('Stored bootstrap password does not match the existing account')
                salt = secrets.token_bytes(16)
                store.replace(connection, 'user', name, {**user.body, 'salt': salt.hex(),
                              'hash': password_hash(password, salt)})
        config.update(profile_version=profile['profile_version'], policy_version=profile['policy_version'])
        write_config(config_path.with_suffix('.pending.json'), config)
    with store.engine.begin() as connection:
        store.lock(connection)
        activate_pending(config_path, current(store, connection, settings)['profile_version'])


if __name__ == '__main__':
    main()
