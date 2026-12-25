"""Register the two Hugging Face chat profiles in the local SPL runtime.

Run inside the core/bootstrap environment (same environment as
``deploy.vm.register-agents-profile``).  The primary profile becomes the
document-assistant profile; ``<primary>-shop`` is the second immutable profile
for the customer-support assistant.  Both use the existing Qwen detector
policy; no customer-model provider is used in this fork.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from deploy.vm.runtime_config import activate_pending, write_config
from policy.candidate import CandidateThresholds
from policy.decision import QWEN_ON_SECRET_POLICY
from src.spl.ingestion.wire import Fault
from src.spl.persistence.store import Store
from src.spl.registry.config import Settings
from src.spl.registry.profiles import ProfileInput, current, new_profile

DOCS_TOOLS = ['list_documents', 'search_documents', 'read_document', 'create_document', 'edit_document']
SHOP_TOOLS = ['list_orders', 'get_order', 'change_address', 'request_refund']


def ensure_profile(store, connection, settings, profile_id, tools, args):
    try:
        active = current(store, connection, settings, profile_id)
    except Fault as error:
        if error.code != 'PROFILE_UNAVAILABLE':
            raise
        active = None
    unchanged = (
        active is not None
        and active['policy_version'] == QWEN_ON_SECRET_POLICY
        and list(active['tools']) == tools
        and active['review_threshold'] == args.review_at
        and active['review_seconds'] == args.review_seconds
    )
    if unchanged:
        return active, False
    profile = new_profile(
        store, connection, settings,
        ProfileInput(policy_version=QWEN_ON_SECRET_POLICY, tools=tools,
                     recipients=['test-recipient'], review_threshold=args.review_at,
                     review_seconds=args.review_seconds),
        'maintenance', args.reason, expected=active['profile_version'] if active else None,
        profile_id=profile_id,
    )
    return profile, True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--review-at', type=int, default=50)
    parser.add_argument('--block-at', type=int, default=80)
    parser.add_argument('--review-seconds', type=int, default=900)
    parser.add_argument('--reason', default='HF_CHATBOTS_V1')
    parser.add_argument('--runtime-dir', type=Path, default=Path('/bootstrap'))
    args = parser.parse_args()
    if not 0 < args.review_at < args.block_at <= 100:
        parser.error('нужно 0 < review_at < block_at <= 100')
    if not 1 <= args.review_seconds <= 900:
        parser.error('review-seconds должен быть в диапазоне 1..900')

    settings = Settings.load()
    store = Store(settings.database_url, settings.fingerprint_key, settings.audit_key)
    config_path = args.runtime_dir / 'config.json'
    pending_path = config_path.with_suffix('.pending.json')
    shop_id = settings.profile_id + '-shop'
    with store.engine.begin() as connection:
        store.lock(connection)
        active = current(store, connection, settings)
        activate_pending(config_path, active['profile_version'])
        config = json.loads(config_path.read_text(encoding='utf-8'))
        if (config['profile_version'], config['policy_version'], config['review_at']) != (
                active['profile_version'], active['policy_version'], active['review_threshold']):
            raise RuntimeError('Runtime configuration does not match the active database profile')
        CandidateThresholds(args.review_at, args.block_at, config['qwen_from'], config['qwen_through'])
        docs, docs_changed = ensure_profile(store, connection, settings, settings.profile_id, DOCS_TOOLS, args)
        shop, shop_changed = ensure_profile(store, connection, settings, shop_id, SHOP_TOOLS, args)
        extras = [{'profile_id': shop_id, 'profile_version': shop['profile_version'],
                   'policy_version': shop['policy_version'], 'review_at': args.review_at,
                   'block_at': args.block_at}]
        changed = docs_changed or shop_changed or config.get('profiles', []) != extras
        if changed:
            config.update(profile_version=docs['profile_version'], policy_version=docs['policy_version'],
                          review_at=args.review_at, block_at=args.block_at, profiles=extras)
            write_config(pending_path, config)
    if changed:
        with store.engine.begin() as connection:
            store.lock(connection)
            active = current(store, connection, settings)
            if active['profile_version'] != docs['profile_version']:
                raise RuntimeError('Active profile changed during registration')
            activate_pending(config_path, active['profile_version'])
    print(json.dumps({
        'docs': {'profile_id': docs['profile_id'], 'profile_version': docs['profile_version'],
                 'tools': docs['tools']},
        'shop': {'profile_id': shop['profile_id'], 'profile_version': shop['profile_version'],
                 'tools': shop['tools']},
        'changed': changed,
    }, ensure_ascii=False))


if __name__ == '__main__':
    main()
