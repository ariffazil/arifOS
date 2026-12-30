# Witness-less Ledger

Merges that proceeded with the **External Witness Check (W³)** red. Each is
**PROVISIONAL (unwitnessed)**: not a verified merge. Required by the W³ gate
message in `.github/workflows/external-witness.yml`. Append-only; history is
never erased. A later valid attestation is recorded as a retroactive review on
the same row, it does not delete the row.

| # | Date (+08) | PR | Code head merged | Authorised by | Reason witness absent | Compensating evidence | Retro review |
|---|---|---|---|---|---|---|---|
| 1 | 2026-12-30 | #1175 | `e2d9804a6a106412cfc58ffd9c9f65dc4e83ae30` (fix `55ffe1f` + test) | Arif (F13), "path 3" 2026-12-30 11:08 | Invited witness (github:azwafazil) had not attested; fleet has no other non-author identity | Live session_id bearer-token leak in production (`77ce8f1`) and on `main`; regression guard `tests/runtime/test_session_id_token_leak_guard.py` passes on `55ffe1f`, fails on `main@6508fcc` and `77ce8f1`; required check Test Suite (3.13) green | Pending: github:azwafazil |
| 2 | 2026-12-30 | #1177 | `f8ea9cd53e29b6905aa23aea16191c053235d2cb` (deploy main-only gate) | Arif (F13), "Merge #1177" 2026-12-30 11:43 | Fleet has no non-author witness identity; no attestation requested | Hermetic deploy-gate tests 10/10 green in CI; required Test Suite (3.13) green; change only adds refusals (fail-closed), no runtime code touched | Not requested |
| 3 | 2026-12-30 | #1182 | `0356adf3bd0b98030a1b3734831a6df48152fabf` (four kernel fixes and two corrections from review) | Arif (F13), "execute all and deploy live to reality" 2026-12-30 23:25 | Fleet has no non-author witness identity; no attestation requested | 24 new tests, 16 fail on `b4d5a1e` and all pass here; whole suite of 754 files run offline by the author on both: no new failure; automatic Codex and CodeRabbit reviews found a trace-sender defect, fixed in `fc7bdc3`, and one older test that expected an untrue claim, fixed in `0356adf`; merged only with the required checks Test Suite (3.13) and deploy-gate green | Not requested |
| 4 | 2026-12-31 | #1183 | `1ac4a9a512ccbedc9ede72d3a14134046747b60f` (a judge reply names the gate, not the reading) | Arif (F13), "execute all and deploy live to reality" 2026-12-30 23:25 | Fleet has no non-author witness identity; no attestation requested | 6 new tests, all fail on `468300d` and pass here; whole suite of 755 files run offline by the author on both: no new failure; merged only with the required checks Test Suite (3.13) and deploy-gate green | Not requested |
