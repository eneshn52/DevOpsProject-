# FR-19 — Blocked tasks

A pending task displays **Blocked by** followed by the keys of all failed or
cancelled prerequisites, including indirect ones. Plan details return
`blocked` and `blockedBy`. Project progress counts each blocked task once
under `BLOCKED` and excludes it from `PENDING`.

The stored status stays `PENDING`. Requeuing the last failed prerequisite
clears the label on refresh. The scheduler still waits for all direct
prerequisites to complete. No migration is needed.

Run `USE_SQLITE=1 python -m pytest -q` to verify.
