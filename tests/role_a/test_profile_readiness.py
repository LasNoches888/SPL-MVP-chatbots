"""Регресс: готовность профиля не зависит от того, какая версия профиля активна.

Проверяем ровно те сравнения, которые делает RuntimePolicy.ready: версия профиля,
политика, порог REVIEW и готовность детекторов. Именно на них ломался /health/ready,
когда в контейнере оставался старый config.
"""

from dataclasses import dataclass

from policy.candidate import CandidateThresholds
from policy.ports import Health, Readiness, ReasonCode, TrustedProfile
from src.spl.ingestion.runtime_policy import RuntimePolicy

PROFILE = {
    'service_id': 'spl-vm',
    'profile_id': 'vm-profile',
    'client_instance_id': 'vm-client',
    'profile_version': 'a' * 32,
    'policy_version': 'vm-v1',
    'review_threshold': 80,
}


def trusted_profile(review_at: int = 80) -> TrustedProfile:
    return TrustedProfile(
        'spl-vm', 'vm-profile', 'a' * 32, 'vm-v1', 'vm-v1', 'd1-test', 'spl-vm-qwen',
        CandidateThresholds(review_at, 100, 9, 79),
        frozenset({ReasonCode.INPUT_RISK_REQUIRES_REVIEW}), 'operator',
        signal_ttl_seconds=(),
    )


@dataclass
class StubRuntime:
    status: Readiness = Readiness.OK

    def ready(self, profile) -> Health:
        return Health(self.status)


def build(review_at: int = 80, client_instance_id: str = 'vm-client') -> RuntimePolicy:
    return RuntimePolicy(StubRuntime(), trusted_profile(review_at), client_instance_id)


def test_matching_profile_is_ready():
    assert build().ready(PROFILE) is True


def test_other_profile_version_is_not_ready():
    assert build().ready({**PROFILE, 'profile_version': 'b' * 32}) is False


def test_other_policy_version_is_not_ready():
    assert build().ready({**PROFILE, 'policy_version': 'vm-v2'}) is False


def test_review_threshold_must_match_config_band():
    assert build(review_at=50).ready(PROFILE) is False
    assert build(review_at=80).ready({**PROFILE, 'review_threshold': 50}) is False


def test_unavailable_detector_blocks_readiness():
    policy = RuntimePolicy(StubRuntime(Readiness.UNAVAILABLE), trusted_profile(), 'vm-client')
    assert policy.ready(PROFILE) is False
