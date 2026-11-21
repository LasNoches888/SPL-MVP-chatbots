"""Зарегистрировать новый профиль с REVIEW-полосой (тестовый профиль стенда).

Профиль в PostgreSQL неизменяем: чтобы изменить пороги, создаётся новая версия профиля,
после чего обновляется runtime/config.json (review_at/block_at/profile_version).
Запускать внутри контейнера core:

    docker compose ... run --rm --no-deps -v "$PWD/runtime/core:/bootstrap:rw" \
        -v "$PWD/deploy/vm:/app/deploy/vm:ro" core python deploy/vm/register-review-profile.py \
        --review-at 80 --block-at 100
"""

import argparse
import json
from pathlib import Path

from deploy.vm.runtime_config import activate_pending, write_config
from policy.candidate import CandidateThresholds
from policy.decision import QWEN_ON_SECRET_POLICY, QWEN_ON_UNSEEN_TEXT_POLICY
from src.spl.persistence.store import Store
from src.spl.registry.config import Settings
from src.spl.registry.profiles import ProfileInput, current, new_profile

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--review-at', type=int, required=True)
    parser.add_argument('--block-at', type=int, required=True)
    parser.add_argument('--review-seconds', type=int, choices=range(1, 901), metavar='1..900')
    parser.add_argument('--reason', default='REVIEW_BAND_TEST')
    parser.add_argument('--runtime-dir', type=Path, default=Path('/bootstrap'))
    parser.add_argument('--policy-version', choices=('vm-v1', QWEN_ON_UNSEEN_TEXT_POLICY, QWEN_ON_SECRET_POLICY),
                        help='версия политики для нового профиля (по умолчанию текущая)')
    args = parser.parse_args()
    if not 0 < args.review_at < args.block_at <= 100:
        parser.error('нужно 0 < review_at < block_at <= 100')

    settings = Settings.load()
    store = Store(settings.database_url, settings.fingerprint_key, settings.audit_key)
    config_path = args.runtime_dir / 'config.json'
    pending_path = config_path.with_suffix('.pending.json')
    with store.engine.begin() as connection:
        store.lock(connection)
        active = current(store, connection, settings)
        activate_pending(config_path, active['profile_version'])
        config = json.loads(config_path.read_text(encoding='utf-8'))
        if (config['profile_version'], config['policy_version'], config['review_at']) != (
                active['profile_version'], active['policy_version'], active['review_threshold']):
            raise RuntimeError('Runtime configuration does not match the active database profile')
        CandidateThresholds(args.review_at, args.block_at, config['qwen_from'], config['qwen_through'])
        version = args.policy_version or active['policy_version']
        profile = active
        seconds = args.review_seconds or active['review_seconds']
        if (args.review_at, args.block_at, version, seconds) != (
                config['review_at'], config['block_at'], config['policy_version'], active['review_seconds']):
            profile_input = ProfileInput(policy_version=version, tools=active['tools'], recipients=active['recipients'],
                                         review_threshold=args.review_at, review_seconds=seconds)
            profile = new_profile(store, connection, settings, profile_input, 'maintenance', args.reason,
                                  expected=active['profile_version'])
            config.update(profile_version=profile['profile_version'], policy_version=version,
                          review_at=args.review_at, block_at=args.block_at)
            # Stage before commit. A retry can finish an interrupted activation.
            write_config(pending_path, config)
    with store.engine.begin() as connection:
        store.lock(connection)
        active = current(store, connection, settings)
        if active['profile_version'] != profile['profile_version']:
            raise RuntimeError('Active profile changed during registration')
        activate_pending(config_path, active['profile_version'])
    print(json.dumps({'profile_version': profile['profile_version'], 'review_at': args.review_at,
                      'block_at': args.block_at, 'review_threshold': profile['review_threshold'],
                      'policy_version': profile['policy_version'], 'review_seconds': profile['review_seconds']},
                     ensure_ascii=False))


if __name__ == '__main__':
    main()
