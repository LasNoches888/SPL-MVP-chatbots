import json
from types import SimpleNamespace

import pytest

from policy.candidate import CandidateThresholds
from policy.ports import Health, Readiness, TrustedProfile
from src.spl.ingestion.runtime_policy import RuntimePolicy
from src.spl.ingestion.wire import Fault
from src.spl.web.views import _apply_runtime_profile, _stage_runtime_profile


class StubRuntime:
    def ready(self, profile):
        return Health(Readiness.OK)


def test_profile_change_updates_config_and_readiness(tmp_path, monkeypatch):
    config = {
        'profile_version': 'v1', 'policy_version': 'vm-v1', 'rules_ref': 'rules',
        'test_recipient': 'test-recipient', 'review_at': 50, 'block_at': 90,
        'qwen_from': 9, 'qwen_through': 79, 'd1_weights': '/models/d1-weights.json',
        'd1_threshold': '/models/d1-threshold.json', 'qwen_endpoint': 'http://127.0.0.1:58082',
        'qwen_alias': 'spl-vm-qwen',
    }
    path = tmp_path / 'config.json'
    path.write_text(json.dumps(config), encoding='utf-8')
    profile = TrustedProfile('service', 'profile', 'v1', 'vm-v1', 'rules', 'd1-test', 'qwen-test',
                             CandidateThresholds(50, 90, 9, 79), frozenset(), 'operators')
    service = SimpleNamespace(policy=RuntimePolicy(StubRuntime(), profile, 'client'))
    monkeypatch.setenv('SPL_RUNTIME_CONFIG', str(path))

    active = {'service_id': 'service', 'client_instance_id': 'client', 'profile_id': 'profile',
              'profile_version': 'v2', 'policy_version': 'vm-v1', 'review_threshold': 80}
    proposal = {'profile_version': 'v2', 'policy_version': 'vm-v1', 'review_threshold': 80}
    with pytest.raises(ValueError):
        _stage_runtime_profile(service, {**proposal, 'review_threshold': 90})
    staged = _stage_runtime_profile(service, proposal)
    with pytest.raises(Fault):
        _apply_runtime_profile(service, staged, 'v1')
    assert json.loads(path.read_text(encoding='utf-8')) == config
    assert service.policy.profile == profile
    _apply_runtime_profile(service, staged, 'v2')

    stored = json.loads(path.read_text(encoding='utf-8'))
    assert (stored['profile_version'], stored['review_at']) == ('v2', 80)
    assert service.policy.ready(active) is True
