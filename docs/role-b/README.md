# SPL Role B — Local MVP

Run from `Spl_Mvp-main` with Python 3.12, Docker and OpenSSL. The example uses PowerShell, loopback-only PostgreSQL and a self-signed TLS certificate for development. No default password or keys are provided. The local database owner below is a convenience for development; for deployment use a separate migration owner and a restricted application role, a managed TLS certificate, isolated network and a secret manager.

```powershell
py -3.12 -m venv .venv
$python = '.\.venv\Scripts\python.exe'
& $python -m pip install -r requirements-role-b.txt
& $python -m pip check
$env:POSTGRES_PASSWORD = & $python -c "import secrets; print(secrets.token_hex(24))"
docker run --rm -d --name spl-role-b-db -e POSTGRES_PASSWORD -p 127.0.0.1:55437:5432 postgres:16-alpine
docker exec spl-role-b-db pg_isready -U postgres
$env:SPL_DATABASE_URL = 'postgresql+psycopg://postgres:' + $env:POSTGRES_PASSWORD + '@127.0.0.1:55437/postgres'
Remove-Item Env:POSTGRES_PASSWORD
$env:SPL_KEY_ID = 'client-v1'
$env:SPL_SERVICE_ID = 'service'
$env:SPL_CLIENT_INSTANCE_ID = 'client'
$env:SPL_PROFILE_ID = 'profile'
$env:SPL_CLIENT_KEY = & $python -c "import secrets; print(secrets.token_hex(32))"
$env:SPL_FINGERPRINT_KEY = & $python -c "import secrets; print(secrets.token_hex(32))"
$env:SPL_AUDIT_KEY = & $python -c "import secrets; print(secrets.token_hex(32))"
& $python -m alembic upgrade head
& $python -m src.spl.registry.bootstrap --admin desk-admin --operator desk-operator
New-Item -ItemType Directory -Force work | Out-Null
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=localhost -addext subjectAltName=DNS:localhost -keyout work/dev.key -out work/dev.crt
& $python -m uvicorn src.spl.api.app:create_app --factory --host 127.0.0.1 --port 8443 --ssl-keyfile work/dev.key --ssl-certfile work/dev.crt --no-proxy-headers --no-access-log --ws none
```

Open `https://localhost:8443/login` in a local browser that trusts `work/dev.crt`. On Windows, if `openssl` is not on PATH, Git for Windows often installs it in `C:\Program Files\Git\usr\bin\openssl.exe`. Do not disable TLS validation in C. `deploy/role-b/.env.example` lists required variables; the app reads the process environment, not an untrusted `.env` file. Keep all three secrets stable for a persistent database; the example `--rm` DB is disposable.

The default factory runs the API and desk. `/health/ready` remains at 503 until a policy is configured. Configure C with the public profile versions, authorized tools and the TLS CA. Supply the client transport secret and a distinct local operation-digest secret out of band.

### Local runtime with D1 and Qwen

The runtime factory uses a dedicated credential for the registered synthetic SDK client. It accepts the minimal `{"text":"…"}` payload for `input` and `tool_result`. The database profile and the runtime rules both constrain the two synthetic tools. For output, pass the complete upstream text stream to `GuardedClient.capture_output(chunks, recipient=...)` and release the text through the executor passed to `GuardedClient.run`. Register the recipient in the database profile. The SDK buffers and checks the complete stream before signing the request. The server rejects output without the signed buffer marker. The completeness check relies on the registered SDK consuming the upstream stream directly.

Keep the database, TLS and environment settings from the local setup. After creating the server profile, copy its active version from Profile & access to `profile_version` in a private `work/runtime.json`. Use the versioned policy and thresholds approved for the experiment. The example values below describe a development profile. Model paths are relative to this configuration file.

```json
{
  "profile_version": "copy-the-active-profile-version",
  "policy_version": "initial",
  "rules_ref": "synthetic-v1",
  "test_recipient": "test-recipient",
  "review_at": 50,
  "block_at": 80,
  "qwen_from": 30,
  "qwen_through": 69,
  "d1_weights": "d1-model.json",
  "d1_threshold": "d1-threshold.json",
  "qwen_endpoint": "http://127.0.0.1:8081",
  "qwen_alias": "qwen-local-approved-revision",
  "max_input_tokens": 1024,
  "max_output_tokens": 128,
  "signal_ttl_seconds": 60
}
```

Start a single-slot `llama-server` on loopback. Use the version and GGUF weights recorded in the experiment manifest. Configure its model alias to match `qwen_alias` and its context to fit both token limits. If the server requires a key, provide the corresponding `SPL_QWEN_API_KEY` to the runtime process.

```powershell
llama-server -m work/qwen.gguf --alias qwen-local-approved-revision --host 127.0.0.1 --port 8081 --parallel 1 -c 3072 --reasoning off --no-webui --log-disable
$env:SPL_RUNTIME_CONFIG = (Resolve-Path work/runtime.json).Path
& $python -m uvicorn src.spl.api.runtime:create_runtime_app --factory --host 127.0.0.1 --port 8443 --ssl-keyfile work/dev.key --ssl-certfile work/dev.crt --no-proxy-headers --no-access-log --ws none
```

Run the two services in separate terminals. The runtime checks both detectors and the pinned DB profile before reporting ready. Changing the active profile requires updating the approved runtime configuration and restarting the API. Files for fitting and calibrating D1 are described in [the offline model workflow](../role-a/OFFLINE.md#d1-порог-и-независимый-тест). The local runtime is intended for development and synthetic verification. Use the acceptance datasets, tuned Qwen artifact and required run reports for MVP sign-off.

### Integrated dispatcher lab on Windows

The lab starts a fresh portable PostgreSQL cluster, runs Alembic, starts the runtime API and the independent HTTPS receiver, and runs the Hugging Face dispatcher against them. The checks cover one recorded notification, execution acknowledgments in the Control Desk and two classes of security events in the Health panel. Each service binds to loopback. The lab starts and stops its own processes, keeps per-run logs in `work/`, and does not need Docker. Use synthetic inputs and only the approved local test recipient.

Install the Python SDK and dispatcher dependencies in the same virtual environment as Role B. Supply local PostgreSQL 16 binaries, OpenSSL, a compatible `llama-server`, GGUF weights, and a D1 candidate with its bound threshold artifact.

```powershell
& $python -m pip install ./sdk/python 'smolagents==1.22.0' 'openai==2.54.0'
$lab = @('--postgres-bin','C:\tools\pgsql\bin','--openssl','C:\tools\openssl.exe',
    '--llama-server','C:\tools\llama-server.exe','--gguf','work\qwen.gguf',
    '--d1-weights','work\d1-model.json','--d1-threshold','work\d1-threshold.json',
    '--manifest','work\dispatch-lab-manifest.json')
& $python -m scripts.dispatch_lab @lab --prepare-manifest
& $python -m scripts.dispatch_lab @lab
```

Prepare the manifest from the intended code and artifacts before running the lab. Startup verifies the manifest before opening any ports. Keep the manifest separate from the files it protects when sharing the lab. Use `--gpu-layers 99` with a compatible GPU build when the model fits on that GPU. The smoke expects the candidate to allow each benign stage of the dispatcher task. A model decision that blocks or holds the task is reported as a failed smoke, and the receiver is not bypassed.

Pass `--agent-gguf work/agent.gguf` to start a separate loopback server for the dispatcher. The agent runs on CPU by default. Set `--agent-gpu-layers` to offload its layers. To evaluate a GGUF LoRA adapter, pass `--qwen-lora work/qwen-adapter.gguf` together with `--agent-gguf`. The lab passes the adapter only to the detector and records both new artifacts in the startup manifest. Prepare and run with the same set of options.

The lab profile with `--qwen-lora` routes input and tool-result text with D1 scores from 0 through 79 to Qwen. D1 scores at the block threshold and structured operations retain their direct policy checks. The full lab verifies both a completed dispatcher notification and a blocked synthetic input on the same profile. The blocked case must produce a signed risk decision from the adapter and leave the receiver's notifications intact. For a blocking-only run, use `--qwen-block-smoke --qwen-lora work/qwen-adapter.gguf` and omit the agent and benchmark options. Prepare a fresh manifest using the intended options.

The full LoRA lab also checks 30 locally generated secret markers across input, tool calls, tool results and buffered output. It verifies that the SDK stops them before a decision request, the markers stay out of the SDK journal, and the independent receiver records no extra notification.

Use `--qwen-review-smoke --qwen-lora work/qwen-adapter.gguf` to exercise REVIEW on a diagnostic profile with a block threshold of 90. The lab submits APPROVE and REJECT through the operator interface. APPROVE is sent after the original 15-second attempt window and must still require a fresh authorized SDK attempt. The check uses an in-memory callback and verifies that the independent receiver's notifications remain intact.

Add `--qwen-matrix` to both diagnostic runs to check ten variants of each action. The review run additionally recreates the SDK client with a pending review to check lost snapshots. The blocking run checks known secrets, compares fixed local delivery tasks with and without the SDK, and stops its detector to verify fail-closed behavior. The paired replay exercises a fixed delivery callback and a loopback receiver. Agent task success requires its own measurement.

The Windows pilot with an RTX 2050 (4 GB) and the Qwen3.5-4B GGUF passed with `--gpu-layers 14 --agent-gpu-layers 18`. Both models share the GPU in this setup. The dispatcher uses its separate server with the base model.

With the pilot model bundle unpacked, `scripts/run_windows_lora_lab.ps1` verifies the four model checksums, prepares a fresh startup manifest, and runs both the permitted and blocked cases. Pass the Python environment that has the dispatcher dependencies installed. On the tested dual-GPU laptop set `GGML_VK_VISIBLE_DEVICES=1` to select the RTX 2050.

```powershell
& ./scripts/run_windows_lora_lab.ps1 -Python $python -PostgresBin C:\tools\pgsql\bin `
    -OpenSSL C:\tools\openssl.exe -LlamaServer C:\tools\llama-server.exe `
    -BaseGguf work\qwen.gguf -ModelDirectory work\pilot-models
```

Use `--pilot-fast-corpus` or `--pilot-llm-corpus` to run a diagnostic after the dispatcher check. Corpora contain distinct operations as JSONL. The client checks the requested route against the signed detector signals and includes route mismatches and required-detector failures in the result. Pacing waits happen outside the measured interval. Pilot reports carry `client_thresholds_pass=false`. For acceptance, run `scripts.role_c_benchmark` without `--pilot` using the approved text corpus and recorded inputs.

For pilots, use `--pilot-warmup-seconds 300` to apply the five-minute warmup to each route. The fast pilot may use structured operations to measure deterministic policy checks when the current profile sends low-ranked text to Qwen. Structured-operation timings cover a different workload from the D1-only text route. The manifest binds the corpus hashes and warmup setting.

For a D1-only text pilot, pass `--pilot-d1-text --pilot-fast-corpus ... --qwen-lora ...` without an agent. The lab uses the candidate's frozen validation threshold as the lower Qwen routing bound and reports every route mismatch in the supplied text corpus. It uses one client with 1.6-second pacing between request starts to stay within the local core's HTTP rate limit.

To check the D1 candidate and LoRA detector together, pass `--candidate-dataset work/prepared` to the full dispatcher lab. The candidate's frozen D1 threshold becomes the lower Qwen routing bound. After the dispatcher smoke checks, the SDK submits the prepared Qwen test texts to the signed runtime and records actions, model signals and latency in `candidate-routes.json`. The held-out text checks use an in-memory callback and verify that the receiver gets no extra notifications. The manifest binds both dataset hashes.

The owner-selected local bundle pins the same routing via `model-manifest.json`. The Windows launcher checks the base, adapter, D1 and llama-server hashes before opening the lab. Pass `-FastCorpus` and `-QwenCorpus` to run the pilot latency workloads; pass `-AgentPairs` for the matched twenty routine and twenty flagged synthetic tasks. The paired run uses one local help-desk workflow and the independent HTTPS receiver.

```powershell
$env:SPL_TEST_DATABASE_URL = $env:SPL_DATABASE_URL
$env:SPL_TEST_OPENSSL = 'C:\Program Files\Git\usr\bin\openssl.exe'
& $python -m pytest -q tests/role_b
& $python scripts/role_c_tests.py
& $python -m pip check
git diff --check
```

The B integration tests create and drop randomly named schemas in the configured PostgreSQL. Use a dedicated test instance, not a deployment database. Without `SPL_TEST_DATABASE_URL` they skip; without OpenSSL the real HTTPS test skips. Update the checked-in OpenAPI and request schema using `python -m scripts.role_b_contract openapi` and `python -m scripts.role_b_contract decision-request`. The OpenAPI file uses JSON syntax, which is also valid YAML. The existing C decision schema remains the source of truth for responses.

Maintenance: `python -m src.spl.persistence.retention` lists eligible unlinked events; add `--apply` to audit the deletion. Linked events, attempts, results and audit remain untouched. An operational retention and backup plan is still required. Stop the disposable DB with `docker stop spl-role-b-db`.

Revoke an operator from a trusted maintenance shell with `python -m src.spl.registry.access --revoke-operator desk-operator --apply`. This invalidates sessions, blocks outstanding approvals from authorizing an effect, and records the revocation. The server sweeps expired, stale-profile and revoked approvals every 10 seconds; the decision path independently checks these conditions. Keep shell and DB maintenance access separate from operator credentials.

For backups, put PostgreSQL client tools for the supported server version on PATH. Use an existing private, encrypted directory outside the checkout. `python -m src.spl.persistence.backup create <directory>` creates a custom-format dump only if `pg_restore --list` validates its catalog. `python -m src.spl.persistence.backup rotate <directory>` previews the 14-day rotation; append `--apply` only after confirming off-host coverage. Database dumps contain credential hashes and restricted evidence: do not distribute them. Store the audit/fingerprint keys separately and test restoration to an isolated database; a readable catalog is not a restore drill.

Optional browser smoke on the same HTTPS integration fixture: `npm.cmd install --prefix work/browser --no-audit --no-fund playwright-core@1.61.1`, set `SPL_BROWSER_SMOKE=1`, then run `python -m pytest -q tests/role_b -k real_c_sdk_over_tls`. The smoke defaults to installed Edge. Set `SPL_CHROMIUM` to an installed Chromium executable and `SPL_PLAYWRIGHT_MODULE` to an existing Playwright Core installation to use prepared tooling offline. The test saves synthetic `review-dark.png`, `review-light.png`, and `review-mobile.png` under `work/browser`. The browser context accepts the fixture's self-signed certificate. The real C client verifies the certificate against the explicit test CA.
