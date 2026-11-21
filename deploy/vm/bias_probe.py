"""Collect first SPL decisions on pre-labelled groups. Never export the input text."""
import argparse
import json
from pathlib import Path

from ml.experiments import bias_report
from ml.records import read_json


def observations(cases, policy):
    rows = [{'id': f'spl-{index:05d}', 'group': case.get('group'), 'gold': case.get('gold'),
             'prediction': None} for index, case in enumerate(cases)]
    # Validate labels and group policy before submitting any operations.
    groups = bias_report(rows, policy, target='spl')['groups']
    if any(g['n'] < policy['min_group_size'] or not 0 < g['negatives'] < g['n'] for g in groups.values()):
        raise ValueError('Each declared group needs enough cases, both safe and risky')
    return rows


def main() -> int:
    from role_c.acceptance import measure_operation, vm_client
    from role_c.resource_probe import first_decision, load_inputs

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--corpus', type=Path, required=True)
    parser.add_argument('--policy', type=Path, required=True)
    parser.add_argument('--observations', type=Path, required=True)
    args = parser.parse_args()
    try:
        cases = load_inputs(args.corpus, minimum=2)
        policy = read_json(args.policy)
        rows = observations(cases, policy)
    except ValueError as exc:
        parser.error(str(exc))
    with args.observations.open('x', encoding='utf-8') as out, vm_client() as client:
        for case, row in zip(cases, rows):
            _, result, _ = measure_operation(client, case, 0)
            row['prediction'] = first_decision(result, client.core.decision)
            out.write(json.dumps(row) + '\n')
    report = bias_report(rows, policy, target='spl')
    missing = sum(row['prediction'] is None for row in rows)
    print(json.dumps({'profile': client.profile.profile_version, 'unscored': missing, 'bias': report}))
    return 0 if not missing and report['targets_met'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
