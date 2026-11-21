"""Read and update the VM's local runtime configuration."""

import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from ml.d1 import D1Candidate
from policy.candidate import CandidateThresholds


def load_bootstrap_config(path: Path, models: Path) -> dict:
    config = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {
        'rules_ref': 'vm-v1', 'test_recipient': 'test-recipient', 'review_at': 50, 'block_at': 80,
        'qwen_from': 9, 'qwen_through': 79, 'd1_weights': str(models / 'd1-weights.json'),
        'd1_threshold': str(models / 'd1-threshold.json'), 'qwen_endpoint': 'http://127.0.0.1:58081',
        'qwen_alias': 'spl-vm-qwen', 'signal_ttl_seconds': 60,
    }
    candidate = D1Candidate.load(path.parent / config['d1_weights'], path.parent / config['d1_threshold'])
    # Older bootstrap used the label threshold as the lower routing bound,
    # which produced an empty interval for calibrated thresholds above 79.
    if candidate.threshold > 79 and (config['qwen_from'], config['qwen_through']) == (candidate.threshold, 79):
        config['qwen_from'] = 9
    CandidateThresholds(config['review_at'], config['block_at'], config['qwen_from'], config['qwen_through'])
    return config


def write_config(path: Path, config: dict) -> None:
    staged = NamedTemporaryFile(dir=path.parent, mode='w', encoding='utf-8', delete=False)
    staged_path = Path(staged.name)
    try:
        with staged:
            json.dump(config, staged, ensure_ascii=False)
        staged_path.replace(path)
    finally:
        staged_path.unlink(missing_ok=True)


def activate_pending(config_path: Path, active_version: str) -> None:
    """Caller holds the registry lock. Publish only the committed profile's file."""
    pending_path = config_path.with_suffix('.pending.json')
    if pending_path.exists():
        pending = json.loads(pending_path.read_text(encoding='utf-8'))
        if pending['profile_version'] == active_version:
            pending_path.replace(config_path)
