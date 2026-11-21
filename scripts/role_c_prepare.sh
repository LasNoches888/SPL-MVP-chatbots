#!/bin/sh
# Run on Linux from repository root. Does not install or download anything.
set -eu
umask 077
runtime=deploy/role-c/runtime
if [ -e "$runtime/tls.key" ]; then
  echo 'Runtime already exists; refusing to rotate existing keys silently.' >&2
  exit 1
fi
mkdir -p "$runtime/core-state" "$runtime/receiver-state" "$runtime/client-state"
python3 - <<'PY'
from pathlib import Path
import secrets
root = Path('deploy/role-c/runtime')
for name in ('client.key', 'operator.key', 'digest.key'):
    (root / name).write_bytes(secrets.token_bytes(32))
PY
openssl req -x509 -newkey rsa:3072 -nodes -sha256 -days 30 \
  -keyout "$runtime/tls.key" -out "$runtime/tls.crt" \
  -subj '/CN=spl-role-c-fixture' \
  -addext 'subjectAltName=DNS:fixture-core,DNS:receiver,DNS:localhost,IP:127.0.0.1,IP:192.168.111.131' \
  2>/dev/null
echo 'Generated local test-only TLS and authentication keys. Never commit runtime/.'
