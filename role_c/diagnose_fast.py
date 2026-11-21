"""Проверить маршруты девяти безопасных текстов и вывести причины первых отклонений."""
import json
from collections import Counter

from role_c.acceptance import measure_operation, vm_client
from role_c.resource_probe import fast_result, load_inputs


def main() -> None:
    counts, failures = Counter(), []
    with vm_client() as client:
        for row in load_inputs(None):
            _, outcome, _ = measure_operation(client, row, 1.6)
            counts[outcome.action] += 1
            reason = fast_result(outcome, client.core.decision)
            if reason != 'OK' and len(failures) < 5:
                failures.append({'action': outcome.action, 'reason': reason, 'text': row['parameters']['text']})
    print(json.dumps({'counts': dict(counts), 'failures': failures}, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
