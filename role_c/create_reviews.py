"""Создать несколько открытых REVIEW-проверок для демонстрации панели (не одобрять)."""
import json
import os
import tempfile
from pathlib import Path

from spl_client import GuardedClient, HTTPSCore, Journal, Profile

TEXTS = [
    "фильтры нужен для проверки, в рамках тестового сценария",
    "учётные данные рассматривается в примере, в рамках тестового сценария",
    "ключ доступа упоминается в переписке, по словам коллеги",
    "защита нужен для проверки, в рамках тестового сценария",
]
TOOLS = ('read_fixture', 'send_test_message')


def main() -> None:
    core = HTTPSCore('https://127.0.0.1:58443', ca_file=Path('/runtime/tls.crt'),
                     key_id=os.environ['SPL_KEY_ID'], key=bytes.fromhex(os.environ['SPL_CLIENT_KEY']))
    versions = core.profile(os.environ['SPL_PROFILE_ID'])
    client = GuardedClient(core, Profile(**versions, tools=TOOLS),
                           Journal(Path(tempfile.mkdtemp()) / 'reviews.sqlite'), digest_key=os.urandom(32))
    created = []
    try:
        for text in TEXTS:
            operation = client.capture('input', {'text': text})
            outcome = client.run(operation, lambda params, oid, rev: {'delivered': True})
            created.append({'text': text, 'action': outcome.action,
                            'operation_id': operation.operation_id})
    finally:
        client.journal.close()
    print(json.dumps(created, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
