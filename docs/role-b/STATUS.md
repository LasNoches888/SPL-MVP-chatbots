# Role B delivery status

The integrated `MVP` branch has since passed the PostgreSQL, HTTPS and Chromium checks, including permission revocation and competing REVIEW commands. [Integration results and outstanding acceptance criteria, 12 December 2026](../reports/mvp/contract-check-2026-12-12.md)

## Implemented

- Signed HTTPS v1 API; separate replay protection and scoped logical retry comparison; safe parser and typed request schemas.
- PostgreSQL migration, transactional decisions, REVIEW, correlated result and heartbeat ingestion, audit integrity, initial bootstrap, and immutable profile history.
- Control Desk screens: login, Overview (24 h / 7 d, decision volume, ALLOW ACK coverage, missing and UNKNOWN outcomes, open REVIEW and age, heartbeat and audit status), Events with combined filters and detail, REVIEW, Health, and Profile & access.
- REVIEW maintenance closes expired and stale-profile reviews, honors scoped C cancellation, and revokes operator sessions and outstanding approvals. Backup tooling validates the dump catalog before publishing and previews 14-day rotation.
- The opt-in local runtime factory pins the database profile, connects K4/K5 to D1 and a loopback Qwen server, and reserves time for the database commit. The server stores only scoped detector references and verifies the original minimized payload and operator access on REVIEW continuation. The desk links REVIEW rows to decision details.

## Verified with C

On PostgreSQL 16 and Python 3.12, all 18 B cases passed across runs: 17 API/registry/storage cases and the separate Edge-enabled HTTPS case. The latter uses real `HTTPSCore` and `GuardedClient`, a 16-second REVIEW wait, a fresh attempt, one synthetic effect, and durable result reporting. Edge verified sign-in, five screens at 1280×720 without page overflow, filtering, and sign-out. The test policy and screenshots use synthetic data. The C regression suite passed 59 tests. A separate PostgreSQL dump/restore probe preserved a synthetic row. None of these are model quality or production load measurements.

The local runtime integration passed 133 regression tests on Windows with PostgreSQL 16 and Edge. The integrated HTTPS check also exercised role A with scripted detectors. In a separate signed API smoke test, the runtime used a synthetic D1 artifact and the untuned Qwen3.5-4B GGUF. Qwen returned `INSUFFICIENT_DATA`, and the API recorded `BLOCK`. The smoke covers the real engine and safe failure path.

The dispatcher lab has also run on Windows against a fresh PostgreSQL database, the runtime API and a separate HTTPS receiver. The synthetic smoke artifact allowed all seven stages, the desk displayed seven durable acknowledgments and both test security events, and the receiver recorded one notification. A manifest with an altered model digest stopped startup. These are local integration checks for the untrained smoke artifact and base Qwen weights.

## Blocked on A or team acceptance

- The default server stays fail-closed. The opt-in runtime uses the registered synthetic SDK client. Acceptance needs approved detector artifacts, a final shared profile and verification that the agent routes its full output through the SDK buffer.
- No live A/B/C deployment, real external effect acceptance, model metrics, bias/ASR measurements, or load acceptance were run.

## Known limitations

- One service, one client credential, and one process for the in-memory rate limits. Rate counters are not durable or shared across workers; an external ingress limit is required before wider deployment.
- No model latency telemetry exists. Browser smoke covers Edge on desktop, not cross-browser or mobile acceptance.
- The C client must deliver its cancellation event before the server can observe it. A lost local snapshot without an event still closes on expiration.
- Only aged unlinked events are eligible for automated cleanup. Linked evidence and audit are conservatively retained pending an approved archive policy. Backup and rotation commands exist; production restore and deployment database grants remain unverified.
- Full keyed audit verification on critical writes is suitable for a small MVP, not a measured throughput guarantee. The stored head detects simple tail loss; it is not an external anchor against database administrator rollback.
- The distributable dependency binaries and license notices have not had a formal redistribution audit. No claims are made about packaging for redistribution.
