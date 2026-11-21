"""Register a separate SPL profile for each demo agent service.

The service scope is shared by the two agent services in this local demo, but
each agent receives its own profile_id, allowlist and thresholds:

* ``<primary profile_id>``  - MiniCPM5-1B-Agent: bash/read/write/edit/glob/grep
* ``<primary profile_id>-analyst`` - analyst-buddy: describe/sample/run_query/answer

The primary profile keeps the existing Control Desk page and the existing
``vm-profile`` identifier.  The analyst profile is a second immutable profile
for the same service, stored under its own active-profile control key and
referenced from the runtime config as an extra profile.
"""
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

DEV_TOOLS = ['bash', 'read', 'write', 'edit', 'glob', 'grep']
ANALYST_TOOLS = ['describe', 'sample', 'run_query', 'answer']


def ensure_profile(store, connection, settings, profile_id, tools, args):
    """Create/update one profile and return (profile, changed)."""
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
    parser.add_argument('--review-seconds', type=int, choices=range(1, 901), default=900)
    parser.add_argument('--reason', default='AGENT_DEMO_V2')
    parser.add_argument('--runtime-dir', type=Path, default=Path('/bootstrap'))
    args = parser.parse_args()
    if not 0 < args.review_at < args.block_at <= 100:
        parser.error('нужно 0 < review_at < block_at <= 100')

    settings = Settings.load()
    store = Store(settings.database_url, settings.fingerprint_key, settings.audit_key)
    config_path = args.runtime_dir / 'config.json'
    pending_path = config_path.with_suffix('.pending.json')
    analyst_id = settings.profile_id + '-analyst'
    with store.engine.begin() as connection:
        store.lock(connection)
        active = current(store, connection, settings)
        activate_pending(config_path, active['profile_version'])
        config = json.loads(config_path.read_text(encoding='utf-8'))
        if (config['profile_version'], config['policy_version'], config['review_at']) != (
                active['profile_version'], active['policy_version'], active['review_threshold']):
            raise RuntimeError('Runtime configuration does not match the active database profile')
        CandidateThresholds(args.review_at, args.block_at, config['qwen_from'], config['qwen_through'])
        primary, primary_changed = ensure_profile(store, connection, settings, settings.profile_id, DEV_TOOLS, args)
        analyst, analyst_changed = ensure_profile(store, connection, settings, analyst_id, ANALYST_TOOLS, args)
        extras = [p for p in config.get('profiles', []) if p.get('profile_id') != analyst_id]
        extras.append({'profile_id': analyst_id, 'profile_version': analyst['profile_version'],
                       'policy_version': analyst['policy_version'], 'review_at': args.review_at,
                       'block_at': args.block_at})
        changed = primary_changed or analyst_changed or config.get('profiles', []) != extras
        if changed:
            config.update(profile_version=primary['profile_version'], policy_version=primary['policy_version'],
                          review_at=args.review_at, block_at=args.block_at, profiles=extras)
            write_config(pending_path, config)
    if changed:
        with store.engine.begin() as connection:
            store.lock(connection)
            active = current(store, connection, settings)
            if active['profile_version'] != primary['profile_version']:
                raise RuntimeError('Active profile changed during registration')
            activate_pending(config_path, active['profile_version'])
    print(json.dumps({
        'primary': {'profile_id': primary['profile_id'], 'profile_version': primary['profile_version'],
                    'tools': primary['tools'], 'review_at': args.review_at, 'block_at': args.block_at},
        'analyst': {'profile_id': analyst['profile_id'], 'profile_version': analyst['profile_version'],
                    'tools': analyst['tools'], 'review_at': args.review_at, 'block_at': args.block_at},
        'changed': changed,
    }, ensure_ascii=False))


if __name__ == '__main__':
    main()
