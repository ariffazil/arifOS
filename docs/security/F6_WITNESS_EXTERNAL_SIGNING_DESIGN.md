# F6 Human Witness — Known Limitations & Out-of-Server Signing Design

> **Status:** Design proposal ONLY. NOT implemented in this branch (`agy-cli/f6-witness-hardening-20261229`).
> **Purpose:** Clearly separate what local field/hash validation closes from what requires an out-of-server cryptographic key.

## 1. Known Limitations (Cannot Be Closed by Field Checks Alone)

Hardening `_witness_status` and `f6_witness_review.py` closes accidental, sloppy, and naive forgery paths (missing mandatory fields, `REJECT`/`DEFER` counted as `REVIEWED`, future timestamps, cross-actor session misuse, agent-flagged `--confirm`, unequal report hashes).

However, **against a root-privileged local process on KVM8**, field checks alone CANNOT stop:

1. **Direct ledger edits (`human_witness.jsonl`):** any process with write access to `/var/lib/arifos/human_witness.jsonl` can craft a complete row with matching fields and recompute `source_record_hash`.
2. **Environment variable stripping:** agent detection inspects environment variables (`CLAUDECODE`, `AGY_SESSION_ID`, etc.). A local process invoked with `env -i` clears those markers.
3. **Synthetic PTY creation:** `authenticated_tty` verifies `isatty()`, tty path in evidence, and UID ownership. A root process can allocate a pseudo-terminal (`pty.openpty()`) to impersonate an interactive terminal.
4. **Non-adversarial `source_record_hash`:** recomputing SHA-256 catches accidental corruption or partial edits, not intentional rewriting by an attacker who can also replace the hash.
5. **No external hash-chain witness:** without an off-host mirror or append-only external anchor, truncation or rollback of the tail row cannot be detected locally.

Therefore, **do not claim local validation makes F6 witness forgery-proof against root**.

## 2. Proposed Out-of-Server Signing Architecture (Design Only)

To prove a human personally approved a specific meter report even if a server agent holds `root`:

1. **Off-server private key (never touches KVM8):**
   - Store the human signing key exclusively outside the VPS — e.g., **phone passkey / WebAuthn FIDO2** (preferred for zero-friction mobile approval) or a **hardware SSH `ed25519-sk` security key** (YubiKey/Touch ID).
2. **Pinned public key on KVM8:**
   - Store only the public key in a `chattr +i` canon file (e.g., `/etc/arifos/f6_witness_pubkeys.json`) audited in git. Agents cannot mint signatures with it.
3. **Single-use challenge bound to exact report & chain:**
   - Server displays the frozen 6-meter report plus a short-lived challenge (`TTL <= 5 min`):
     `prev_row_hash || report_sha256 || act_type || sha256(statement) || nonce || issued_at`
   - Human approves on phone / hardware key; signature returns to KVM8.
4. **Fail-closed verification in `_witness_status`:**
   - Verify Ed25519/WebAuthn signature against the pinned public key.
   - Verify `nonce` has never been used (monotonic replay ledger), `issued_at` is fresh and not in the future, and `prev_row_hash` matches the previous line.
   - Require `report_sha256` match and `act_type == "acceptance"`.
5. **Optional external truncation witness:**
   - Mirror `(record_id, row_hash, prev_row_hash, signed_at)` to an off-server append-only target (e.g., GitHub release/commit or Telegram witness log) so tail rollback is detectable.

## 3. Non-Scope for Current Branch

- No WebAuthn relay, passkey registration, FIDO2 verification, or external mirroring is built in this branch.
- Implement out-of-server signing as a separate, F13-authorized project once this branch is reviewed and merged.
