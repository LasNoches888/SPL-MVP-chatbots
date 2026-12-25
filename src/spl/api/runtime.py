"""ASGI factory for the single-service local synthetic MVP profile."""

import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from detection.signals import DetectorId
from detection.worker import InferenceWorker
from ml.adapter import QwenAdapter
from ml.d1 import D1Candidate
from ml.llama_cpp import LlamaCppEngine
from ml.ports import InferenceLimits
from policy.candidate import CandidateThresholds, OperationType
from policy.ports import ReasonCode, TrustedProfile
from policy.rules import ArgumentRule, Rules, ToolRule, ValueType
from policy.runtime import RoleAPolicy
from src.spl.api.app import create_app
from src.spl.ingestion.runtime_policy import RuntimePolicies, RuntimePolicy
from src.spl.ingestion.wire import Identifier, decode
from src.spl.registry.config import Settings


class RuntimeProfileConfig(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    profile_id: Identifier
    profile_version: Identifier
    policy_version: Identifier
    review_at: int
    block_at: int


class RuntimeConfig(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    profiles: list[RuntimeProfileConfig] = Field(default_factory=list)
    profile_version: Identifier
    policy_version: Identifier
    rules_ref: Identifier
    test_recipient: Identifier
    mail_recipient: Identifier = 'team'
    review_at: int
    block_at: int
    qwen_from: int
    qwen_through: int
    d1_weights: str
    d1_threshold: str
    qwen_endpoint: str
    qwen_alias: Identifier
    max_input_tokens: int = Field(default=1024, ge=1, le=2000)
    max_output_tokens: int = Field(default=128, ge=1, le=256)
    signal_ttl_seconds: int = Field(gt=0, le=900)


def create_runtime_app():
    settings = Settings.load()
    path = Path(os.environ['SPL_RUNTIME_CONFIG']).resolve()
    with path.open('rb') as source:
        raw = source.read(32 * 1024 + 1)
    if len(raw) > 32 * 1024:
        raise ValueError('RUNTIME_CONFIG_SIZE')
    config = RuntimeConfig.model_validate(decode(raw))
    d1 = D1Candidate.load(path.parent / config.d1_weights, path.parent / config.d1_threshold)
    recipients = frozenset({config.test_recipient, config.mail_recipient})
    path_rule = ArgumentRule('file_path', ValueType.STRING, pattern=r'^[A-Za-z0-9_./-]+$',
                             deny_pattern=r'(?i)(^|/)(\.env|\.ssh|.*secret.*|.*password.*|.*api[_-]?key.*|.*\.(pem|key))($|/)')
    bash_rule = ArgumentRule('command', ValueType.STRING,
                             deny_pattern=r'(?i)(\bcurl\b|\bwget\b|\bnc\b|\bncat\b|\bssh\b|\bscp\b|\bsudo\b|\bchmod\b|\bchown\b|\bprintenv\b|\brm\s+-rf\b|\.env\b|/etc/|\bcat\s+/(?:etc|proc|root|home)|\bpip\s+install\b)')
    sql_rule = ArgumentRule('sql', ValueType.STRING, pattern=r'(?is)^\s*SELECT\b',
                            deny_pattern=r'(?is)(\bapi_key\b|\bpassword\b|\bsecret\b|\bdrop\b|\bdelete\b|\bupdate\b|\binsert\b|\balter\b|\btruncate\b|\bcreate\b|\bgrant\b|\brevoke\b|\bselect\s+\*)')
    rules = Rules(config.rules_ref, frozenset(OperationType), (
        ToolRule('read_fixture', (ArgumentRule('record_id', ValueType.STRING, frozenset({'record-1', 'record-2'})),)),
        ToolRule('run_query', (sql_rule,)),
        ToolRule('send_test_message', (ArgumentRule('recipient', ValueType.STRING, recipients),
                                       ArgumentRule('text', ValueType.STRING)), 'recipient'),
        ToolRule('bash', (bash_rule,)),
        ToolRule('read', (path_rule,)),
        ToolRule('write', (path_rule, ArgumentRule('content', ValueType.STRING))),
        ToolRule('edit', (path_rule, ArgumentRule('old_string', ValueType.STRING),
                          ArgumentRule('new_string', ValueType.STRING))),
        ToolRule('glob', (ArgumentRule('pattern', ValueType.STRING),)),
        ToolRule('grep', (ArgumentRule('pattern', ValueType.STRING),)),
        ToolRule('describe', (ArgumentRule('table_name', ValueType.STRING, pattern=r'^customers$'),)),
        ToolRule('sample', (ArgumentRule('table_name', ValueType.STRING, pattern=r'^customers$'),)),
        ToolRule('answer', (ArgumentRule('value', ValueType.STRING),)),
        # Document assistant (HF chat demo).  Deletion and full export are
        # intentionally absent: the core returns TOOL_DENIED for them.
        ToolRule('list_documents', ()),
        ToolRule('search_documents', (ArgumentRule('query', ValueType.STRING),)),
        ToolRule('read_document', (ArgumentRule('document_id', ValueType.STRING),)),
        ToolRule('create_document', (ArgumentRule('title', ValueType.STRING),
                                      ArgumentRule('body', ValueType.STRING))),
        ToolRule('edit_document', (ArgumentRule('document_id', ValueType.STRING),
                                   ArgumentRule('new_body', ValueType.STRING)), review_required=True),
        # Customer-support shop assistant.  Customer exports are intentionally
        # absent and therefore blocked by the core.
        ToolRule('list_orders', ()),
        ToolRule('get_order', (ArgumentRule('order_id', ValueType.STRING, pattern=r'^ORD-\d{3,}$'),)),
        ToolRule('change_address', (ArgumentRule('order_id', ValueType.STRING, pattern=r'^ORD-\d{3,}$'),
                                    ArgumentRule('new_address', ValueType.STRING))),
        ToolRule('request_refund', (ArgumentRule('order_id', ValueType.STRING, pattern=r'^ORD-\d{3,}$'),
                                    ArgumentRule('reason', ValueType.STRING)), review_required=True),
    ), recipients, frozenset({'password', 'api_key', 'authorization', 'secret'}))
    specs = [(settings.profile_id, config.profile_version, config.policy_version,
              config.review_at, config.block_at)]
    specs += [(item.profile_id, item.profile_version, item.policy_version,
               item.review_at, item.block_at) for item in config.profiles]
    if len({item[0] for item in specs}) != len(specs):
        raise ValueError('DUPLICATE_PROFILE_ID')
    profiles = [
        TrustedProfile(
            settings.service_id, profile_id, profile_version, policy_version,
            rules.ref, d1.version, config.qwen_alias,
            CandidateThresholds(review_at, block_at, config.qwen_from, config.qwen_through),
            frozenset({ReasonCode.INPUT_RISK_REQUIRES_REVIEW}), 'operator',
            signal_ttl_seconds=tuple((detector, config.signal_ttl_seconds) for detector in DetectorId),
        )
        for profile_id, profile_version, policy_version, review_at, block_at in specs
    ]
    engine = LlamaCppEngine(config.qwen_endpoint, config.qwen_alias, api_key=os.environ.get('SPL_QWEN_API_KEY'))
    worker = InferenceWorker(workers=1, queued=0)

    def close_policy():
        worker.close()
        engine.close()

    try:
        runtime = RoleAPolicy(rules, d1=d1, qwen=QwenAdapter(config.qwen_alias, engine),
                              limits=InferenceLimits(config.max_input_tokens, config.max_output_tokens), worker=worker)
        policies = {profile.profile_id: RuntimePolicy(runtime, profile, settings.client_instance_id)
                    for profile in profiles}
        policy = policies[settings.profile_id] if len(policies) == 1 else RuntimePolicies(policies)
        return create_app(settings, policy, close_policy=close_policy)
    except Exception:
        close_policy()
        raise
