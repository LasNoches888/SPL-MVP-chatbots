"""Полный REVIEW-цикл на живом стенде: 10 ожиданий, 5 одобрений, 5 отказов.

Создаёт REVIEW-операции текстами из полосы review_at..block_at, оператор через Control Desk
(сессия + CSRF) одобряет 5 и отклоняет 5; первое одобрение — после ожидания >15 с.
Для одобренных выполняется повторная попытка и проверяется эффект.

Запуск внутри контейнера core:

    SPL_OPERATOR_PASSWORD=... docker compose ... run --rm --no-deps < /dev/null \
        -e SPL_OPERATOR_PASSWORD -v "$PWD/runtime/receiver:/receiver:ro" core \
        python -m role_c.review_cycle
"""

import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from role_c.acceptance import EffectReceiver, vm_client
from role_c.acceptance_matrix import BORDERLINE


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Desk:
    def __init__(self, password: str):
        self.password = password
        self.url = os.environ.get('SPL_CORE_URL', 'https://127.0.0.1:58443').rstrip('/')
        certificate = Path(os.environ.get('SPL_RUNTIME', '/runtime')) / 'tls.crt'
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=certificate)),
            urllib.request.HTTPCookieProcessor(), NoRedirect())
        self.csrf = None

    def login(self, review_id: str) -> None:
        page = self.opener.open(self.url + '/login', timeout=15).read().decode()
        token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
        body = urllib.parse.urlencode({'csrf': token, 'name': 'spl-operator',
                                       'password': self.password}).encode()
        try:
            self.opener.open(urllib.request.Request(self.url + '/login', data=body), timeout=15)
        except urllib.error.HTTPError as error:
            if error.code not in (302, 303):
                raise
        page = self.opener.open(self.url + f'/desk/reviews?review_id={review_id}', timeout=15).read().decode()
        match = re.search(r'name="csrf" value="([^"]+)"', page)
        if match is None:
            raise RuntimeError('CSRF_NOT_FOUND')
        self.csrf = match.group(1)

    def command(self, review_id: str, outcome: str) -> dict:
        body = json.dumps({'expected_version': 1, 'outcome': outcome,
                           'reason': 'VERIFIED' if outcome == 'APPROVE' else 'RISK'}).encode()
        request = urllib.request.Request(self.url + f'/v1/reviews/{review_id}/commands', data=body,
                                         headers={'Content-Type': 'application/json',
                                                  'X-SPL-CSRF': self.csrf or ''})
        with self.opener.open(request, timeout=15) as response:
            return json.loads(response.read().decode())


def run_cycle(client, receiver, desk):
    operations = [client.capture('input', {'text': text}) for text in BORDERLINE]
    ids = {op.operation_id for op in operations}
    if receiver.recorded(ids):
        raise RuntimeError('Acceptance operation already present in receiver')
    held = []
    for op in operations:
        outcome = client.run(op, receiver.record)
        if (outcome.action, outcome.execution_status, outcome.reason) == ('REVIEW', 'NOT_EXECUTED', 'REVIEW_HELD'):
            held.append((op, client.pending[op.operation_id][2]))

    report = {'created': len(operations), 'review_pending': len(held), 'result': 'MISMATCH'}
    if len(operations) != 10 or len(held) != 10 or receiver.recorded(ids):
        return report
    desk.login(held[0][1])
    wait_started = time.monotonic()
    time.sleep(16)
    report['waited_seconds'] = round(time.monotonic() - wait_started, 2)
    approved, rejected = held[:5], held[5:]
    for group, command, state in ((approved, 'APPROVE', 'APPROVED_PENDING_VALIDATION'),
                                  (rejected, 'REJECT', 'REJECTED')):
        for _, review_id in group:
            reply = desk.command(review_id, command)
            if (reply['review_id'], reply['state']) != (review_id, state):
                return report
    report.update(approved=len(approved), rejected=len(rejected))
    if receiver.recorded(ids):
        return report

    def resume_matches(group, expected):
        count = 0
        for op, _ in group:
            outcome = client.resume(op.operation_id)
            count += (outcome.action, outcome.execution_status, outcome.reason) == expected
        return count

    succeeded = resume_matches(approved, ('ALLOW', 'SUCCEEDED', 'EXECUTION_COMPLETE'))
    stopped = resume_matches(rejected, ('BLOCK', 'NOT_EXECUTED', 'REVIEW_CLOSED'))
    expected_effects = {(op.operation_id, op.revision) for op, _ in approved}
    effects = receiver.recorded(ids)
    report.update(executed_after_approval=succeeded, stopped_after_rejection=stopped, independent_effects=len(effects))
    if succeeded == stopped == 5 and effects == expected_effects and report['waited_seconds'] > 15:
        report['result'] = 'OK'
    return report


def main() -> int:
    password = os.environ.get('SPL_OPERATOR_PASSWORD')
    if not password:
        print('SPL_OPERATOR_PASSWORD не задан', file=sys.stderr)
        return 2
    with vm_client() as client:
        report = run_cycle(client, EffectReceiver.from_environment(), Desk(password))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['result'] == 'OK' else 2


if __name__ == '__main__':
    sys.exit(main())
