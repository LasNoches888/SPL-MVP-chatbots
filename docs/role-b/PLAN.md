# Role B delivery matrix

| Milestone | Requirements → code and route | Evidence | State |
|---|---|---|---|
| B-M01 | DATA-01–05 / SEC-02 → `api`, `ingestion/wire.py`, `/v1` | Parser, signed requests, SDK over TLS | Implemented slice |
| B-M02 | STORE / DEC-03 / REL → `persistence`, Alembic, `/v1/{events,heartbeats}` and results | PostgreSQL deduplication, ACK, rollback and integrity | Implemented slice |
| B-M03 | DEC-01–06 → `ingestion/service.py`, review routes | Concurrent review, revalidation; depends on policy adapter | Implemented slice |
| B-M04 | UI / SEC-03 → `web`, `/login`, `/desk/*` | Session, explorer, rendered HTML and Edge smoke | Implemented and verified on Edge |
| B-M05 | PROF / STORE → `registry`, retention and backups | Profile changes, immutable trigger, cleanup, rotation and synthetic restore probe | Partial: archive policy and production restore |
| B-M06 | REL / MVP acceptance → `README.md`, `tests/role_b` | Local server and integration commands | Partial: joined A/C acceptance and deployment hardening |
