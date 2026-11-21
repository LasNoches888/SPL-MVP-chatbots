"""Диагностика готовности профиля: почему /health/ready даёт policy UNAVAILABLE."""

import json
import os
from pathlib import Path

from detection.signals import DetectorId
from detection.worker import InferenceWorker
from ml.adapter import QwenAdapter
from ml.d1 import D1Candidate
from ml.llama_cpp import LlamaCppEngine
from ml.ports import InferenceLimits
from policy.candidate import CandidateThresholds
from policy.ports import ReasonCode, TrustedProfile
from policy.rules import ArgumentRule, Rules, ToolRule, ValueType
from policy.runtime import RoleAPolicy
from src.spl.persistence.store import Store
from src.spl.registry.config import Settings
from src.spl.registry.profiles import current

RUNTIME = Path('/runtime')


def main() -> None:
    settings = Settings.load()
    store = Store(settings.database_url, settings.fingerprint_key, settings.audit_key)
    config = json.loads((RUNTIME / 'config.json').read_text(encoding='utf-8'))
    with store.engine.connect() as connection:
        store.lock(connection)
        profile = current(store, connection, settings)
    d1 = D1Candidate.load(Path(config['d1_weights']), Path(config['d1_threshold']))
    expected = TrustedProfile(
        settings.service_id, settings.profile_id, config['profile_version'], config['policy_version'],
        config['rules_ref'], d1.version, config['qwen_alias'],
        CandidateThresholds(config['review_at'], config['block_at'], config['qwen_from'], config['qwen_through']),
        frozenset({ReasonCode.INPUT_RISK_REQUIRES_REVIEW}), 'operator',
        signal_ttl_seconds=tuple((detector, config['signal_ttl_seconds']) for detector in DetectorId),
    )
    comparisons = {
        'service_id': profile['service_id'] == expected.service_id,
        'client_instance_id': profile['client_instance_id'] == settings.client_instance_id,
        'profile_id': profile['profile_id'] == expected.profile_id,
        'profile_version': profile['profile_version'] == expected.profile_version,
        'policy_version': profile['policy_version'] == expected.policy_version,
        'review_threshold': profile['review_threshold'] == expected.thresholds.review_at,
    }
    rules = Rules(config['rules_ref'], frozenset({}), (ToolRule('read_fixture', ()),),
                  frozenset({config['test_recipient']}), frozenset())
    worker = InferenceWorker(workers=1, queued=0)
    engine = LlamaCppEngine(config['qwen_endpoint'], config['qwen_alias'], api_key=os.environ.get('SPL_QWEN_API_KEY'))
    policy = RoleAPolicy(rules, d1=d1, qwen=QwenAdapter(config['qwen_alias'], engine),
                         limits=InferenceLimits(config.get('max_input_tokens', 1024),
                                                config.get('max_output_tokens', 128)), worker=worker)
    health = policy.ready(expected)
    print(json.dumps({
        'config_version': config['profile_version'],
        'profile_version': profile['profile_version'],
        'review_threshold': profile['review_threshold'],
        'review_at': config['review_at'],
        'comparisons': comparisons,
        'status': health.status.value,
        'reasons': [reason.value for reason in health.reasons],
        'detectors': [str(item) for item in health.detectors],
        'd1_version': d1.version,
    }, ensure_ascii=False, indent=2))
    engine.close()
    worker.close()


if __name__ == '__main__':
    main()
