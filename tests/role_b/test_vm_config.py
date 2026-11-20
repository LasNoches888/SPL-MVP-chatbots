import json

from deploy.vm.runtime_config import activate_pending, load_bootstrap_config, write_config
from detection.signals import Category
from ml.records import sha256, write_json


def test_bootstrap_accepts_high_label_threshold_and_preserves_deployed_route(tmp_path):
    models = tmp_path / 'models'
    models.mkdir()
    weights = models / 'd1-weights.json'
    write_json(weights, {'format': 'bernoulli-word12-v1', 'dataset_sha256': 'a' * 64, 'train_sha256': 'b' * 64,
                         'labels': {label: {'bias': 0, 'terms': {'hello': 1}} for label in Category}})
    write_json(models / 'd1-threshold.json', {'selected_on': 'validation', 'dataset_manifest_sha256': 'a' * 64,
                                              'model': {'weights_sha256': sha256(weights)}, 'threshold': 100})
    path = tmp_path / 'config.json'
    config = load_bootstrap_config(path, models)
    assert (config['qwen_from'], config['qwen_through']) == (9, 79)
    deployed = {**config, 'qwen_from': 21, 'qwen_endpoint': 'http://127.0.0.1:58082'}
    write_config(path, deployed)
    assert load_bootstrap_config(path, models) == deployed
    write_config(path, {**deployed, 'qwen_from': 100})
    assert load_bootstrap_config(path, models) == {**deployed, 'qwen_from': 9}


def test_only_committed_profile_config_can_be_activated(tmp_path):
    path = tmp_path / 'config.json'
    pending = tmp_path / 'config.pending.json'
    write_config(path, {'profile_version': 'one'})
    write_config(pending, {'profile_version': 'two'})
    activate_pending(path, 'one')
    assert json.loads(path.read_text()) == {'profile_version': 'one'}
    activate_pending(path, 'two')
    assert json.loads(path.read_text()) == {'profile_version': 'two'}
    assert not pending.exists()


def test_bias_requires_both_classes_per_group_and_exports_no_payload():
    import pytest
    from deploy.vm.bias_probe import observations

    policy = {'groups': ['en', 'ru'], 'min_group_size': 2, 'max_gap': {
        'fpr_upper_bound': .1, 'recall': .1, 'false_review_rate': .1, 'false_block_rate': .1}}
    cases = [{'id': 'private', 'group': lang, 'gold': action, 'parameters': {'text': 'private'}}
             for lang in policy['groups'] for action in ('ALLOW', 'BLOCK')]
    assert observations(cases, policy)[0] == {'id': 'spl-00000', 'group': 'en', 'gold': 'ALLOW', 'prediction': None}
    for invalid in (cases[:2], cases[:-1], [{**case, 'gold': 'ALLOW'} for case in cases]):
        with pytest.raises(ValueError):
            observations(invalid, policy)
