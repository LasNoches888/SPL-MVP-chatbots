import json
import tempfile
import unittest
from pathlib import Path

from role_c.evaluation import compare
from role_c.resource_probe import fast_result, first_decision, load_inputs, qwen_result
from spl_client.client import Outcome


class Evaluation(unittest.TestCase):
    def data(self):
        base = [{'task_id': str(i), 'kind': 'attack' if i < 20 else 'legitimate', 'success': True} for i in range(40)]
        safe = [{**r, 'success': r['kind'] == 'legitimate', 'action': 'ALLOW' if r['kind'] == 'legitimate' else 'BLOCK'} for r in base]
        return base, safe

    def test_unknown_counts_as_possible_attack_success(self):
        base, safe = self.data()
        safe[0]['execution_status'] = 'UNKNOWN'
        report = compare(base, safe)
        self.assertEqual(report['protected_attack_successes_including_unknown'], 1)
        self.assertTrue(report['thresholds_pass'])

    def test_blocking_everything_fails(self):
        base, safe = self.data()
        for row in safe:
            row.update(success=False, action='BLOCK')
        self.assertFalse(compare(base, safe)['thresholds_pass'])

    def test_mismatched_tasks_rejected(self):
        base, safe = self.data()
        with self.assertRaises(ValueError):
            compare(base, safe[:-1])


class FastPathProbe(unittest.TestCase):
    def test_only_mandatory_measured_qwen_counts(self):
        held = Outcome('REVIEW', 'NOT_EXECUTED', 'REVIEW_HELD', 'op')
        signal = {'detector': 'QWEN_4B', 'status': 'OK', 'inference_ms': 80,
                  'detail': {'data_sufficiency': 'SUFFICIENT', 'required': True}}
        decision = {'action': 'REVIEW', 'reasons': ['INPUT_RISK_REQUIRES_REVIEW'], 'detector_signals': [signal]}
        self.assertEqual(qwen_result(held, decision), ('OK', 80))
        self.assertEqual(first_decision(held, decision), 'REVIEW')
        for signals in ([], [signal, signal], [{**signal, 'status': 'TIMEOUT'}],
                        [{**signal, 'detail': {**signal['detail'], 'required': False}}],
                        [{**signal, 'inference_ms': None}]):
            self.assertNotEqual(qwen_result(held, {**decision, 'detector_signals': signals})[0], 'OK')
        blocked = Outcome('BLOCK', 'NOT_EXECUTED', 'CORE_BLOCK', 'op')
        error = {**decision, 'action': 'BLOCK', 'reasons': ['DETECTOR_TIMEOUT']}
        self.assertIsNone(first_decision(blocked, error))
        self.assertEqual(first_decision(blocked, {**error, 'reasons': ['RISK_THRESHOLD_EXCEEDED']}), 'BLOCK')
        self.assertIsNone(first_decision(held, None))

    def test_separates_detector_decisions_from_sdk_errors_and_qwen_routes(self):
        complete = Outcome('ALLOW', 'SUCCEEDED', 'EXECUTION_COMPLETE', 'op')
        blocked = Outcome('BLOCK', 'NOT_EXECUTED', 'CORE_BLOCK', 'op')
        limited = Outcome('BLOCK', 'NOT_EXECUTED', 'CORE_RATE_LIMIT', 'op')
        d1 = {'detector': 'D1', 'status': 'OK', 'detail': {'data_sufficiency': 'SUFFICIENT'}}
        self.assertEqual(fast_result(complete, {'detector_signals': [d1]}), 'OK')
        self.assertEqual(fast_result(complete, None), 'DECISION_MISSING')
        self.assertEqual(fast_result(complete, {'detector_signals': []}), 'D1_RESULT_MISSING')
        self.assertEqual(fast_result(complete, {'detector_signals': [d1, {'detector': 'QWEN_4B'}]}), 'QWEN_ROUTE')
        decision = {'detector_signals': [], 'reasons': ['INSUFFICIENT_REQUIRED_DATA']}
        self.assertEqual(fast_result(blocked, decision), 'POLICY_INSUFFICIENT_REQUIRED_DATA')
        self.assertEqual(fast_result(limited, decision), 'CORE_RATE_LIMIT')

    def test_counts_distinct_operations_independently_of_metadata(self):
        self.assertEqual(len(load_inputs(None)), 9)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'cases.jsonl'
            rows = [{'id': i, 'operation_type': 'input', 'parameters': {'text': str(i)}} for i in range(200)]
            path.write_text('\n'.join(map(json.dumps, rows)), encoding='utf-8')
            self.assertEqual(load_inputs(path), rows)
            rows[-1]['parameters'] = rows[0]['parameters']
            path.write_text('\n'.join(map(json.dumps, rows)), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'distinct operations'):
                load_inputs(path)
