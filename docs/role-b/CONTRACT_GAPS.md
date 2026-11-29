# Role B contract decisions

- The current C client compares the public-profile body for exact equality. Runtime configuration and immutable history are in the browser desk, not extra public-profile fields.
- C emits `APPLIED` + `NOT_EXECUTED` when it actually applies a BLOCK or holds REVIEW. B stores that as enforcement without evidence of an effect; only `ALLOW` can have an executed outcome.
- C treats the snapshot as authoritative locally; a scoped `ERROR/TASK_CANCELLED` delivered by C closes the matching open server review. Local snapshot loss without a delivered event leaves the review to expire. B accepts no continuation without a new attempt and the original binding.
- The C wire format has no trusted capture time. B bounds `operation_expires_at` relative to the first request timestamp and binds the exact timestamp on continuation, but cannot independently attest the initial capture time.
- C can send allowed arbitrary text under `payload_redacted`. Until A/B approve storage fields, B stores only allowlisted counters and structural fields, and uses the server HMAC fingerprint for exact retry comparison. No arbitrary text is persisted. The adapter receives the ephemeral MINIMIZED value in memory, and must not log or persist it.
- B provides a Python `Policy` integration port rather than the C fixture or an invented A network contract. Connector output still needs formal agreement; with no adapter the server records BLOCK and readiness is unavailable.
- API uses a single registered transport credential and individual browser identities. Cookie-authenticated JSON review commands require a CSRF header. The operator cannot use the shared transport credential to decide reviews.

## Review desk evidence

The desk reads the initial decision, review transitions, final decision and the final decision's correlated result from existing records. A receipt for an earlier attempt does not fill the final ACK. The original decision's reason codes and the operator's command reason are shown separately.

The persisted review binding identifies the operation type and revision. It has no presentation-safe tool or recipient summary, data-size measurement, current C4 snapshot attestation, or separate verified tool/recipient check result. The desk marks these fields unconfirmed or unmeasured. D1 and 4B are displayed independently when their corresponding signals exist. A stored detector status gives no evidence about omitted signals or model latency. Raw payload and digest stay outside the template.
