# Server Requirements & Migration Preflight

Checklist for moving the Face Recognition System to a new server. Run the
automated checker on the **target** machine first, then follow the migration
steps. The checker changes nothing on the host.

```bash
# on the target server, from the project root:
bash scripts/preflight.sh
#   exit 0 = deployable (READY / READY WITH WARNINGS)
#   exit 1 = NOT READY (a hard requirement failed)
```

It reads `./.env` for the Postgres/Redis target, or you can override inline:

```bash
POSTGRES_HOST=db.internal POSTGRES_PORT=5432 POSTGRES_PASSWORD=… bash scripts/preflight.sh
```

---

## 1. Hard requirements (deploy fails without these)

| Requirement | Minimum | Notes |
|-------------|---------|-------|
| OS / arch | Linux x86_64 | ONNX Runtime + CUDA wheels target x86_64 |
| **Python** | **3.12+** | `requires-python >=3.12` (pydantic v2 / typing) |
| **PostgreSQL** | **14+** (16 tested) | the data store |
| **pgvector** | 0.5+ | `CREATE EXTENSION vector` must be possible — `apt install postgresql-<ver>-pgvector` or build from source |
| RAM | 4 GB | 8 GB recommended (ArcFace-r100 ≈ 250 MB resident + Postgres + workers) |
| Disk | 5 GB free | 20 GB recommended: models (170 MB) + GPU pip wheels (~2 GB) + DB growth |
| System libs | libgomp1, libglib2.0-0 | ORT OpenMP + OpenCV; opencv-headless needs no libGL |

**DB growth estimate:** per enrolled face ≈ 512-D embedding (2 KB) + encrypted
thumbnail (~5–15 KB) + HNSW index overhead. ~10 KB/face → 100k faces ≈ 1 GB.

## 2. Optional (improves performance / scale)

| Component | Effect if absent |
|-----------|------------------|
| **NVIDIA GPU** | Falls back to CPU inference, ~10–20× slower. See CPU-only note below. |
| CUDA driver ≥ 525 | Needed for GPU. `onnxruntime-gpu==1.26` bundles the CUDA 12 + cuDNN 9 runtime via pip wheels, so you do **not** need a system CUDA toolkit — only a recent **driver**. |
| Driver ≥ 570 | Required only for Blackwell / RTX 50-series (compute cap 12.0, e.g. RTX 5070). |
| **Redis** | Without `REDIS_URL`, rate-limits & the import job-store use an in-process fallback — fine for a single instance; required for multi-worker/multi-host. |

## 3. GPU server vs CPU-only server

**GPU target** (recommended): the preflight confirms GPU name, VRAM (≥ 4 GB),
driver, and compute capability. Install deps as-is (`requirements.txt` pins
`onnxruntime-gpu==1.26.0` + the `nvidia-*-cu12` runtime wheels).

**CPU-only target**: the system still runs; swap the ONNX runtime before install:

```diff
# requirements.txt
- onnxruntime-gpu==1.26.0
+ onnxruntime==1.26.0
# and drop the nvidia-*-cu12 lines (cublas/cudnn/cuda-runtime/cufft/curand)
```

Expect detection+embedding to go from ~10 ms (GPU) to ~150–250 ms per image on
a modern CPU. For throughput, raise `IMPORT_MAX_WORKERS` and keep batches small.

## 4. Migration steps (after preflight passes)

1. **Copy the project** (git clone or rsync) to the target.
2. **Copy the models** — `./models/arcface_r100.onnx` and
   `./models/scrfd_2.5g_bnkps.onnx` are not in git (170 MB); transfer them
   separately (`scp`/`rsync`), or re-fetch per `scripts/download_models.md`.
3. **Create `.env`** from `.env.example`. Generate fresh secrets on the new host
   — **do not reuse the dev `.env` keys**:
   ```bash
   openssl rand -hex 32           # JWT_SECRET_KEY
   python -c "import os,base64;print('k1:'+base64.urlsafe_b64encode(os.urandom(32)).decode())"  # ENCRYPTION_KEYS
   python -c "import os,base64;print(base64.urlsafe_b64encode(os.urandom(32)).decode())"        # BLIND_INDEX_KEY
   ```
   ⚠️ If you are moving **existing encrypted data**, you must carry over the
   **same** `ENCRYPTION_KEYS` / `BLIND_INDEX_KEY` — new keys cannot decrypt old
   rows. Back them up offline. (A fresh deployment with an empty DB can use new keys.)
4. **Database**: create the role + DB, then let migrations enable pgvector and
   build the schema/HNSW index:
   ```bash
   python -m venv venv && ./venv/bin/pip install -r requirements.txt
   ./venv/bin/alembic upgrade head
   ./venv/bin/python -m scripts.create_admin admin '<StrongPass>'
   ```
5. **Move existing data** (if any): `pg_dump` the old DB and `pg_restore` into the
   new one *before* `alembic upgrade head` if the dump predates a migration, or a
   matching-revision dump after. The embedding column is plaintext pgvector, so a
   standard dump/restore preserves it; encrypted columns move as ciphertext and
   need the same keys (step 3).
6. **Run**: `uvicorn app.main:app --host 0.0.0.0 --port 8000` (or the Docker
   compose in the README). Put TLS, disk encryption and secret management in
   front per `docs/SECURITY_AUDIT.md §8`.

## 5. What the preflight does **not** check (deployer responsibility)

TLS termination, firewall/security groups, systemd/supervisor unit, log
shipping, backups, and the production checklist in
**[SECURITY_AUDIT.md §8](SECURITY_AUDIT.md)** (disk encryption, secret manager,
retention cron, off-box audit archival).
