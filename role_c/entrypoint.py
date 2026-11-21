"""Check the immutable image manifest before starting a role C process."""
import json
import os
import sys
from pathlib import Path
from .monitoring import verify_manifest

manifest = Path("/app/role-c-manifest.json")
if not manifest.is_file():
    print('{"state":"UNAVAILABLE","rule":"MANIFEST_MISSING"}', flush=True)
    raise SystemExit(78)
result = verify_manifest("/app", json.loads(manifest.read_text()))
print(json.dumps(result), flush=True)
if result["state"] != "OK":
    raise SystemExit(78)
if len(sys.argv) < 2:
    raise SystemExit(64)
os.execvp(sys.argv[1], sys.argv[1:])
