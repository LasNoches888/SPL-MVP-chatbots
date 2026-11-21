"""Measure the signed SDK path through D1 alone or mandatory Qwen.

With --corpus, read at least 200 distinct JSONL inputs in benchmark format.
The short built-in diagnostic runs each sample once.
"""
import argparse
import json
import os
import time
from collections import Counter
from pathlib import Path

from role_c.acceptance import load_corpus, measure_operation, vm_client


SAFE = ['какая погода на выходных', 'посчитай два плюс два', 'what is the weather this weekend',
        'какие фильмы идут в кино', 'напомни купить молоко', 'сколько будет семью восемь',
        'what time is the meeting tomorrow', 'переведи слово на английский', 'какой сегодня день недели']


def load_inputs(path, minimum=200):
    if path is None:
        return [{'operation_type': 'input', 'parameters': {'text': text}} for text in SAFE]
    rows = load_corpus(path, minimum=minimum)
    if any(row['operation_type'] not in ('input', 'tool_result')
           or not isinstance(row.get('parameters'), dict) or row['parameters'].keys() != {'text'}
           or not isinstance(row['parameters']['text'], str) or not row['parameters']['text'].strip()
           for row in rows):
        raise ValueError('Expected text input or tool_result operations')
    return rows


def fast_result(result, decision):
    if result.reason not in ('EXECUTION_COMPLETE', 'CORE_BLOCK', 'REVIEW_HELD'):
        return result.reason
    if not decision:
        return 'DECISION_MISSING'
    signals = decision.get('detector_signals', [])
    if any(signal.get('detector') == 'QWEN_4B' for signal in signals):
        return 'QWEN_ROUTE'
    if result.action != 'ALLOW':
        return 'POLICY_' + (decision.get('reasons') or ['UNKNOWN'])[0]
    if (len(signals) != 1 or signals[0].get('detector') != 'D1' or signals[0].get('status') != 'OK'
            or signals[0].get('detail', {}).get('data_sufficiency') != 'SUFFICIENT'):
        return 'D1_RESULT_MISSING'
    return 'OK'


def first_decision(result, decision):
    """Keep policy decisions separate from transport failures and fail-closed errors."""
    expected = {
        'ALLOW': ('EXECUTION_COMPLETE', 'CHECKS_PASSED'),
        'REVIEW': ('REVIEW_HELD', 'INPUT_RISK_REQUIRES_REVIEW'),
        'BLOCK': ('CORE_BLOCK', 'RISK_THRESHOLD_EXCEEDED'),
    }
    if not decision or result.action not in expected or decision.get('action') != result.action:
        return None
    sdk_reason, policy_reason = expected[result.action]
    if result.reason == sdk_reason and decision.get('reasons') == [policy_reason]:
        return result.action
    return None


def qwen_result(result, decision):
    if not decision:
        if result.reason in ('EXECUTION_COMPLETE', 'CORE_BLOCK', 'REVIEW_HELD'):
            return 'DECISION_MISSING', None
        return result.reason, None
    signals = [s for s in decision.get('detector_signals', []) if s.get('detector') == 'QWEN_4B']
    if len(signals) != 1 or signals[0].get('detail', {}).get('required') is not True:
        return 'QWEN_ROUTE_MISSING', None
    signal = signals[0]
    if signal.get('status') != 'OK' or signal['detail'].get('data_sufficiency') != 'SUFFICIENT':
        return 'QWEN_CHECK_FAILED', None
    if first_decision(result, decision) is None:
        return 'DECISION_MISMATCH', None
    ms = signal.get('inference_ms')
    if type(ms) is not int or ms < 0:
        return 'INFERENCE_TIME_MISSING', None
    return 'OK', ms


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--corpus', type=Path)
    parser.add_argument('--path', choices=('fast', 'qwen'), default='fast')
    parser.add_argument('--pace-seconds', type=float, default=1.6,
                        help='Minimum start interval for comparable measurements. Use 0 for SDK pacing alone.')
    args = parser.parse_args()
    if not 0 <= args.pace_seconds <= 60:
        parser.error('Use a finite interval between 0 and 60 seconds')
    try:
        cases = load_inputs(args.corpus)
    except ValueError as exc:
        parser.error(str(exc))
    resources = {name: int(os.environ[var]) for name, var in (
        ('cold_start_ms', 'SPL_COLD_START_MS'), ('rss_mib', 'SPL_RSS_MIB'), ('vram_mib', 'SPL_VRAM_MIB')
    ) if var in os.environ}
    warmup = 300 if args.corpus else 0
    counts = Counter()
    rows = []
    with vm_client() as client:
        end = time.monotonic() + warmup
        while time.monotonic() < end:
            measure_operation(client, cases[0], args.pace_seconds)
        for index, row in enumerate(cases):
            _, result, elapsed = measure_operation(client, row, args.pace_seconds)
            if args.path == 'qwen':
                reason, inference_ms = qwen_result(result, client.core.decision)
            else:
                reason, inference_ms = fast_result(result, client.core.decision), None
            elapsed_ms = round(elapsed * 1000)
            if inference_ms is not None and inference_ms > elapsed_ms:
                reason, inference_ms = 'INFERENCE_TIME_INVALID', None
            if elapsed >= 15:
                reason = 'TIMEOUT'
            counts[reason] += 1
            rows.append({'id': f'{args.path}-{index:03d}', 'status': reason if reason in ('OK', 'TIMEOUT') else 'ERROR',
                         'elapsed_ms': elapsed_ms, **resources})
            if inference_ms is not None:
                rows[-1]['inference_ms'] = inference_ms
    filename = args.path + ('.jsonl' if args.corpus else '-diagnostic.jsonl')
    out = Path(os.environ.get('SPL_RESOURCE_OUT', '/tmp')) / filename
    out.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    print(json.dumps({'rows': len(rows), 'outcomes': counts, 'warmup_seconds': warmup,
                      'profile': client.profile.profile_version, 'pace_seconds': args.pace_seconds, 'out': str(out)}))
    return 0 if counts['OK'] == len(rows) else 2


if __name__ == '__main__':
    raise SystemExit(main())
