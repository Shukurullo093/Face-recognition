# Security Audit & Production-Readiness Review

_Face Recognition System — biometric identity platform_
_Last updated: 2026-12-02_

This document is the security audit requested for the production rollout. It
records the data we hold, how it is now protected, the threat model, what was
hardened in this pass, and the residual risks / operational checklist that remain
the deployer's responsibility.

---

## 1. Data classification

| Data | Sensitivity | Storage | At-rest protection |
|------|-------------|---------|--------------------|
| Person `full_name` | PII | `persons.full_name` | **App-level AES-256-GCM** |
| Person `external_id` | PII (pseudonymous) | `persons.external_id` | **App-level AES-256-GCM** + blind index |
| Person `metadata` | PII (free-form) | `persons.metadata` | **App-level AES-256-GCM** |
| Face `thumbnail` (JPEG crop) | **Biometric** (near-reconstructable) | `faces.thumbnail` | **App-level AES-256-GCM** |
| Face `image_path` | PII (may embed names) | `faces.image_path` | **App-level AES-256-GCM** |
| Face `embedding` (512-D) | **Biometric template** (non-invertible) | `faces.embedding` (pgvector) | DB/disk + access control (see §3) |
| User password | Secret | `users.hashed_password` | bcrypt |
| Client secret | Secret | `api_keys.key_hash` | SHA-256 (high-entropy token) |
| Audit trail | Security record | `audit_events` | Hash-chained, append-only |

## 2. Encryption at rest — design

- **Cipher**: AES-256-GCM (authenticated). Each value is a self-describing token
  `FRC1 | kid | nonce | ciphertext+tag`; the key id is bound as AAD.
  (`app/core/crypto.py`, applied transparently via SQLAlchemy `TypeDecorator`s in
  `app/db/encrypted_types.py`.)
- **Blind indexes**: encrypted `external_id` / `full_name` are not searchable, so
  each also stores `HMAC-SHA256(index_key, normalized(value))` in a `*_bidx`
  column. Lookups and the `external_id` uniqueness constraint run on the blind
  index. A blind index leaks only *equality*, never the plaintext.
- **Key separation**: the encryption key(s) and the blind-index HMAC key are
  distinct secrets (`ENCRYPTION_KEYS`, `BLIND_INDEX_KEY`).
- **Rotation**: `ENCRYPTION_KEYS` holds many `kid:key` entries; `ENCRYPTION_ACTIVE_KID`
  signs new writes while old keys stay loaded so rotated data remains readable.
  (Full re-encryption to a new key is a background migration, not required for
  correctness.)
- **Fail-fast**: `crypto_self_test()` runs at startup; a missing/garbled keyring
  aborts boot instead of silently writing unreadable or plaintext data.

## 3. Why the embedding is *not* app-encrypted

The 512-D ArcFace embedding is the key of the pgvector **HNSW** index; 1:N search
computes cosine distance over it in the database. App-level encryption would make
the column opaque bytes and destroy sub-linear ANN search (forcing a full
decrypt-and-scan on every query). The embedding is a **non-invertible** template
(you cannot reconstruct a face from it), so it is treated as protected by:

1. DB/disk-level encryption (filesystem LUKS / Postgres TDE / cloud volume
   encryption) — **deployer responsibility, see §8**;
2. network isolation + least-privilege DB credentials;
3. the application access controls (RBAC + audit) in front of it.

This is the standard posture for biometric vector search. If a deployment's threat
model requires the template itself encrypted, the only correct option is to drop
HNSW and brute-force decrypt-compare (viable only for small galleries); this was
reviewed and rejected for this platform's scale.

## 4. Authentication & authorization

- **Human users**: OAuth2 password → JWT (HS256), three-tier RBAC
  (`admin > operator > viewer`) enforced in a dependency *before* any DB/ML work.
- **3rd-party machines**: OAuth2 **client-credentials**. A client has a public
  `client_id` + a secret (stored only as SHA-256, shown once). `POST /oauth/token`
  returns a short-lived, **scoped** Bearer JWT. Scopes gate capability:
  `identify` (1:N search) vs `enroll` (registration) — enrollment is impossible
  without the `enroll` scope being explicitly granted.
- **Per-client controls**: `expires_at` (time-boxed access), soft `revoke`
  (`revoked_at`, kept for audit), secret `rotate`, `ip_allowlist` (CIDR),
  per-client `rate_limit`, and daily `quota`. All enforced on every request and
  every denial is audited.
- Legacy `X-API-Key` is still accepted on `/external/search` (identify-only) for
  backward compatibility, subject to the same expiry/IP/rate checks.

## 5. Tamper-evident audit trail

`audit_events` is an **append-only hash chain**: `hash = SHA-256(prev_hash ||
canonical(fields))`, serialized with a Postgres advisory lock. It records auth,
user & client management, person CRUD, consent, erasure, and all 3rd-party access
(success **and** denial). Properties:

- Audit writes use their **own committed transaction**, so a denied/failed request
  that rolls back still leaves a record (failed logins and denied access are
  visible).
- `GET /api/v1/audit/verify` recomputes the whole chain and reports the first
  broken `seq` — editing or deleting any past row is detectable.
- `GET /api/v1/audit/export` streams the full chain as NDJSON for SIEM ingestion.
- Correlation: every request carries an `X-Request-ID` (generated or propagated),
  bound to structured logs and stamped on every audit event.

## 6. Privacy / data lifecycle (GDPR-aligned)

- **Consent**: `consent_status` (unknown/granted/withheld/withdrawn) + `consent_at`
  + `consent_reference`. With `REQUIRE_CONSENT=true`, enrollment is refused unless
  consent is `granted`.
- **Right to erasure**: `DELETE /persons/{id}` performs a **crypto-shred** — every
  face (embedding + encrypted thumbnail) is deleted and PII columns are
  overwritten with a tombstone; `erased_at` is set and the person drops out of
  listings. The row is kept (non-identifying) because logs/audit reference its id —
  erasure removes personal data without rewriting history.
- **Storage limitation**: `DATA_RETENTION_DAYS` sets a per-person `retention_until`;
  `scripts/retention_sweep.py` (run on a schedule) crypto-shreds expired records
  and audits each erasure with `reason=retention_expired`.

## 7. Transport & HTTP hardening

- Security headers on every response: `X-Content-Type-Options`, `X-Frame-Options:
  DENY`, `Referrer-Policy: no-referrer`, a functional `Content-Security-Policy`,
  `Permissions-Policy`, and HSTS **in production**.
- Upload type/size validation (15 MB cap) on all image endpoints.
- CORS is `*` only in `DEBUG`; lock to explicit origins in production.

## 8. Residual risks & production checklist (deployer)

Open items that are **deployment-time** responsibilities, not code:

- [ ] **TLS everywhere.** Terminate HTTPS at the ingress; the app serves plain
      HTTP and relies on the proxy. Webcam capture also needs a secure context.
- [ ] **Disk/DB encryption** for the Postgres volume (protects the embedding — §3).
- [ ] **Secret management.** `.env` is git-ignored; inject `JWT_SECRET_KEY`,
      `ENCRYPTION_KEYS`, `BLIND_INDEX_KEY` from a secrets manager (Vault / cloud
      KMS / k8s secrets), **not** a file on disk. Back up the encryption keys
      offline — losing them is unrecoverable PII loss.
- [ ] **Key rotation cadence** for `JWT_SECRET_KEY` and `ENCRYPTION_KEYS`.
- [ ] **DB least privilege**: the app role needs DML only; no superuser.
- [ ] **Rotate the development keys** shipped in `.env` before go-live (the
      committed example values are placeholders; the local `.env` keys were
      generated for dev and must be replaced).
- [ ] **Schedule** `scripts/retention_sweep.py` (cron / timer / CronJob).
- [ ] **Ship audit** `audit_export.ndjson` to an external, write-once store so the
      chain can be checked against an off-box copy.
- [ ] **Rate-limit / WAF** at the edge in addition to the app limiters.

## 9. Changes made in this audit pass

- Added AES-256-GCM encryption at rest for all PII + biometric thumbnails, with
  blind indexes, key rotation, and a startup self-test (migration `0005`).
- Replaced opaque API keys with OAuth2 client-credentials: scopes, expiry, revoke,
  rotate, IP allowlist, per-client rate + daily quota (migration `0006`).
- Added a tamper-evident, hash-chained audit trail with request correlation,
  verification and NDJSON export (migration `0007`).
- Added consent capture, right-to-erasure (crypto-shred) and a retention sweep.
- Added request-id + security-headers middleware.
- **Fixed a latent bug**: `audit_events.seq` was not declared as a DB identity in
  the ORM, so every audit insert silently failed — audit logging would have been
  a no-op in production. Now generated server-side.
