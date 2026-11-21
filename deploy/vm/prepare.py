"""Initialize a new, loopback-only VM deployment."""

import os
import secrets
import subprocess
from pathlib import Path


def main():
    os.umask(0o077)
    root = Path('runtime')
    root.mkdir()
    for name in ('core', 'receiver', 'receiver-state'):
        (root / name).mkdir()
    db_password, client, fingerprint, audit, receiver, operator = (secrets.token_hex(32) for _ in range(6))
    qwen_key = secrets.token_urlsafe(32)
    (root / 'db.env').write_text(f'POSTGRES_USER=spl\nPOSTGRES_DB=spl\nPOSTGRES_PASSWORD={db_password}\n')
    (root / 'core.env').write_text(
        f'SPL_DATABASE_URL=postgresql+psycopg://spl:{db_password}@127.0.0.1:55473/spl\n'
        f'SPL_CLIENT_KEY={client}\nSPL_FINGERPRINT_KEY={fingerprint}\nSPL_AUDIT_KEY={audit}\n'
        'SPL_KEY_ID=vm-client\nSPL_SERVICE_ID=spl-vm\nSPL_CLIENT_INSTANCE_ID=vm-client\nSPL_PROFILE_ID=vm-profile\n'
        f'SPL_RUNTIME_CONFIG=/runtime/config.json\nSPL_QWEN_API_KEY={qwen_key}\n'
    )
    (root / 'core/qwen.key').write_text(qwen_key + '\n')
    (root / 'receiver/client.key').write_bytes(bytes.fromhex(receiver))
    (root / 'receiver/operator.key').write_bytes(bytes.fromhex(operator))
    for service in ('core', 'receiver'):
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '90',
                        '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost,IP:127.0.0.1',
                        '-keyout', str(root / service / 'tls.key'),
                        '-out', str(root / service / 'tls.crt')], check=True, capture_output=True)


if __name__ == '__main__':
    main()
