"""Capture bounded Qwen predictions from a local llama.cpp server for offline evaluation."""

import argparse
import os
import time
from pathlib import Path

from detection.ports import AllowedEvaluationView, AttemptBudget
from detection.signals import CheckFailure, FailureCode, TechnicalStatus
from ml.datasets import prepared_split
from ml.evaluation import qwen_report
from ml.llama_cpp import LlamaCppEngine
from ml.ports import InferenceLimits
from ml.prompt import analysis_messages
from ml.records import encode, write_json
from ml.validation import validate_analysis


def predict(engine, row, args, limits):
    view = AllowedEvaluationView(row.fragments)
    messages = analysis_messages(view, args.task, args.profile_version)
    ids = frozenset(fragment.fragment_id for fragment in row.fragments)
    started = time.monotonic()
    budget = AttemptBudget(started + args.deadline_ms / 1000)
    attempts = []
    for retry in (False, True):
        if budget.seconds_remaining() <= 0:
            break
        response = engine.generate_json(messages, limits, budget, retry_invalid_json=retry)
        elapsed = round((time.monotonic() - started) * 1000)
        if elapsed >= args.deadline_ms:
            attempts.append({'elapsed_ms': elapsed, 'status': 'TIMEOUT'})
            break
        if isinstance(response, CheckFailure):
            status = 'TIMEOUT' if response.technical_status is TechnicalStatus.TIMEOUT else 'ERROR'
            attempts.append({'elapsed_ms': elapsed, 'status': status})
            break
        attempts.append({'elapsed_ms': elapsed, 'status': 'OK', 'response': response.decode('utf-8', errors='replace')})
        parsed = validate_analysis(response, ids)
        if not isinstance(parsed, CheckFailure) or parsed.reason_code is not FailureCode.INVALID_DETECTOR_OUTPUT:
            break
    return {'id': row.id, 'attempts': attempts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset', 'predictions', 'report'):
        parser.add_argument('--' + name, type=Path, required=True)
    for name in ('endpoint', 'model-alias', 'task', 'profile-version'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--split', choices=('validation', 'test'), required=True)
    parser.add_argument('--input-tokens', type=int, choices=range(1, 2001), default=1024, metavar='1..2000')
    parser.add_argument('--output-tokens', type=int, choices=range(1, 257), default=128, metavar='1..256')
    parser.add_argument('--deadline-ms', type=int, choices=range(1, 15001), default=14500, metavar='1..15000')
    args = parser.parse_args()
    rows, digest = prepared_split(args.dataset, 'qwen', args.split)
    limits = InferenceLimits(args.input_tokens, args.output_tokens)
    engine = LlamaCppEngine(args.endpoint, args.model_alias, api_key=os.environ.get('SPL_QWEN_API_KEY'))
    predictions = []
    try:
        if not engine.ready():
            raise SystemExit('QWEN_NOT_READY')
        with args.predictions.open('xb') as output:
            for row in rows:
                result = predict(engine, row, args, limits)
                output.write(encode(result) + b'\n')
                predictions.append(result)
    finally:
        engine.close()
    report = qwen_report(rows, predictions, deadline_ms=args.deadline_ms, evidence_ids=frozenset(), evidence_review={})
    write_json(args.report, {'scope': 'MODEL_SCREENING_WITHOUT_EVIDENCE_REVIEW', 'model_alias': args.model_alias,
                             'split': args.split, 'split_sha256': digest, 'rows': len(rows), 'metrics': report})
    print(f'{len(rows)} rows, format {report["format_rate"]:.1%}, outcomes {report["outcomes"]}')


if __name__ == '__main__':
    main()
