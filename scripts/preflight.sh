#!/usr/bin/env bash
# =============================================================================
# preflight.sh — Face Recognition System: target-server readiness check
#
# Run this ON THE TARGET SERVER before deploying. It verifies every hard
# requirement (Python, PostgreSQL+pgvector, system libs, resources) and the
# optional ones (GPU/CUDA, Redis), then prints a PASS / WARN / FAIL report.
#
#   Usage:   bash scripts/preflight.sh
#            POSTGRES_HOST=db.internal POSTGRES_PORT=5432 bash scripts/preflight.sh
#
# It reads ./.env (if present) for POSTGRES_* / REDIS_URL, and never changes
# anything on the machine. Exit code: 0 if deployable, 1 if any hard FAIL.
# =============================================================================
set -u

# ---- requirement thresholds (edit if your scale differs) --------------------
PY_MIN_MAJOR=3; PY_MIN_MINOR=12          # project requires-python >=3.12
PG_MIN_MAJOR=14                          # pgvector + modern SQL; project runs 16
RAM_MIN_GB=4;  RAM_REC_GB=8
DISK_MIN_GB=5; DISK_REC_GB=20
VRAM_REC_MB=4000                         # ArcFace-r100 + SCRFD + CUDA context
APP_PORT="${APP_PORT:-8000}"

# ---- cosmetics --------------------------------------------------------------
if [ -t 1 ]; then G='\033[0;32m'; Y='\033[0;33m'; R='\033[0;31m'; B='\033[1m'; N='\033[0m'; else G=''; Y=''; R=''; B=''; N=''; fi
PASS=0; WARN=0; FAILN=0
ok()   { printf "  ${G}PASS${N}  %-22s %s\n" "$1" "$2"; PASS=$((PASS+1)); }
warn() { printf "  ${Y}WARN${N}  %-22s %s\n" "$1" "$2"; WARN=$((WARN+1)); }
fail() { printf "  ${R}FAIL${N}  %-22s %s\n" "$1" "$2"; FAILN=$((FAILN+1)); }
section() { printf "\n${B}%s${N}\n" "$1"; }
have() { command -v "$1" >/dev/null 2>&1; }

# ---- load DB/redis settings from .env (specific keys only, no sourcing) -----
envval() { # envval KEY  -> prints value from ./.env, stripping quotes
  [ -f .env ] || return 0
  grep -E "^${1}=" .env 2>/dev/null | tail -1 | cut -d= -f2- | sed -e 's/^["'"'"']//' -e 's/["'"'"']$//'
}
PGHOST="${POSTGRES_HOST:-$(envval POSTGRES_HOST)}"; PGHOST="${PGHOST:-localhost}"
PGPORT="${POSTGRES_PORT:-$(envval POSTGRES_PORT)}"; PGPORT="${PGPORT:-5432}"
PGUSER="${POSTGRES_USER:-$(envval POSTGRES_USER)}"; PGUSER="${PGUSER:-postgres}"
PGDB="${POSTGRES_DB:-$(envval POSTGRES_DB)}";       PGDB="${PGDB:-postgres}"
PGPASS="${POSTGRES_PASSWORD:-$(envval POSTGRES_PASSWORD)}"
REDIS_URL="${REDIS_URL:-$(envval REDIS_URL)}"

printf "${B}=== Face Recognition System — server preflight ===${N}\n"
printf "host=%s  date=%s\n" "$(hostname 2>/dev/null || echo '?')" "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

# =============================================================================
section "1. Operating system"
OS="$(uname -s)"; ARCH="$(uname -m)"
[ "$OS" = "Linux" ] && ok "os" "Linux ($ARCH)" || warn "os" "$OS — tested on Linux only"
[ "$ARCH" = "x86_64" ] || warn "arch" "$ARCH — ONNX/CUDA wheels target x86_64"
if have ldd; then
  GLIBC="$(ldd --version 2>/dev/null | head -1 | grep -oE '[0-9]+\.[0-9]+' | head -1)"
  [ -n "$GLIBC" ] && ok "glibc" "$GLIBC"
fi

# =============================================================================
section "2. Python"
PY=""
for c in python3.12 python3 python; do have "$c" && { PY="$c"; break; }; done
if [ -z "$PY" ]; then
  fail "python" "no python3 found — install Python >= ${PY_MIN_MAJOR}.${PY_MIN_MINOR}"
else
  PV="$($PY -c 'import sys;print("%d.%d.%d"%sys.version_info[:3])' 2>/dev/null)"
  PMAJ="$($PY -c 'import sys;print(sys.version_info[0])')"; PMIN="$($PY -c 'import sys;print(sys.version_info[1])')"
  if [ "$PMAJ" -gt "$PY_MIN_MAJOR" ] || { [ "$PMAJ" -eq "$PY_MIN_MAJOR" ] && [ "$PMIN" -ge "$PY_MIN_MINOR" ]; }; then
    ok "python" "$PV ($PY)"
  else
    fail "python" "$PV — project requires >= ${PY_MIN_MAJOR}.${PY_MIN_MINOR}"
  fi
  $PY -c 'import venv' 2>/dev/null && ok "venv" "available" || warn "venv" "python3-venv missing (needed to build the virtualenv)"
  have pip3 || $PY -m pip --version >/dev/null 2>&1 && ok "pip" "available" || warn "pip" "pip missing (apt install python3-pip)"
fi

# =============================================================================
section "3. CPU / memory / disk"
CORES="$(nproc 2>/dev/null || echo '?')"
[ "$CORES" != "?" ] && { [ "$CORES" -ge 2 ] && ok "cpu cores" "$CORES" || warn "cpu cores" "$CORES — recommend >= 2"; }
if have free; then
  RAM_GB="$(free -g | awk '/^Mem:/{print $2}')"
  RAM_MB="$(free -m | awk '/^Mem:/{print $2}')"
  if [ "$RAM_MB" -ge $((RAM_REC_GB*1024)) ]; then ok "ram" "${RAM_GB} GB"
  elif [ "$RAM_MB" -ge $((RAM_MIN_GB*1024)) ]; then warn "ram" "${RAM_GB} GB — recommend >= ${RAM_REC_GB} GB"
  else fail "ram" "${RAM_GB} GB — need >= ${RAM_MIN_GB} GB"; fi
fi
DISK_GB="$(df -Pk . 2>/dev/null | awk 'NR==2{printf "%d", $4/1048576}')"
if [ -n "$DISK_GB" ]; then
  if [ "$DISK_GB" -ge "$DISK_REC_GB" ]; then ok "disk free" "${DISK_GB} GB"
  elif [ "$DISK_GB" -ge "$DISK_MIN_GB" ]; then warn "disk free" "${DISK_GB} GB — recommend >= ${DISK_REC_GB} GB (models + DB + pip wheels)"
  else fail "disk free" "${DISK_GB} GB — need >= ${DISK_MIN_GB} GB"; fi
fi

# =============================================================================
section "4. GPU / CUDA  (optional — CPU fallback works, ~10-20x slower)"
if have nvidia-smi && nvidia-smi >/dev/null 2>&1; then
  GNAME="$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -1)"
  GVRAM="$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>/dev/null | head -1)"
  GDRV="$(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -1)"
  GCAP="$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null | head -1)"
  ok "gpu" "$GNAME (cc $GCAP)"
  # VRAM
  if [ -n "$GVRAM" ]; then
    [ "$GVRAM" -ge "$VRAM_REC_MB" ] && ok "vram" "${GVRAM} MiB" || warn "vram" "${GVRAM} MiB — recommend >= ${VRAM_REC_MB} MiB"
  fi
  # driver vs CUDA 12 (onnxruntime-gpu 1.26 ships CUDA 12 kernels)
  DMAJ="$(echo "$GDRV" | cut -d. -f1)"
  if [ -n "$DMAJ" ]; then
    if [ "$DMAJ" -ge 570 ]; then ok "nvidia driver" "$GDRV (CUDA 12.x + Blackwell/sm_120 ok)"
    elif [ "$DMAJ" -ge 525 ]; then
      case "$GCAP" in 12.*) warn "nvidia driver" "$GDRV — sm_120 (RTX 50xx) needs >= 570";; *) ok "nvidia driver" "$GDRV (CUDA 12.x ok)";; esac
    else fail "nvidia driver" "$GDRV — CUDA 12.x needs driver >= 525"; fi
  fi
  # compute capability floor for ort 1.26 CUDA 12
  CCMAJ="$(echo "$GCAP" | cut -d. -f1)"
  [ -n "$CCMAJ" ] && [ "$CCMAJ" -lt 7 ] 2>/dev/null && warn "compute cap" "$GCAP — ort 1.26 CUDA12 targets cc >= 7.0 (use CPU build on older GPUs)"
else
  warn "gpu" "no NVIDIA GPU detected — install onnxruntime (CPU) instead of onnxruntime-gpu; expect ~10-20x slower inference"
fi

# =============================================================================
section "5. PostgreSQL + pgvector  (HARD requirement)"
printf "  target: %s@%s:%s/%s\n" "$PGUSER" "$PGHOST" "$PGPORT" "$PGDB"
PG_REACH=0
if have pg_isready; then
  if pg_isready -h "$PGHOST" -p "$PGPORT" >/dev/null 2>&1; then ok "pg reachable" "$PGHOST:$PGPORT"; PG_REACH=1
  else warn "pg reachable" "pg_isready says $PGHOST:$PGPORT not accepting (may just need to be started)"; fi
fi
if have psql; then
  # -w = never prompt interactively; connect timeout so the checker can't hang.
  export PGPASSWORD="$PGPASS" PGCONNECT_TIMEOUT=5
  psqlq() { psql -w -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$PGDB" -tAc "$1" 2>/dev/null | tr -d '[:space:]'; }
  SRV_VER="$(psqlq 'SHOW server_version;')"
  if [ -n "$SRV_VER" ]; then
    PG_REACH=1
    SVMAJ="$(echo "$SRV_VER" | cut -d. -f1)"
    [ "$SVMAJ" -ge "$PG_MIN_MAJOR" ] && ok "pg version" "$SRV_VER" || fail "pg version" "$SRV_VER — need >= $PG_MIN_MAJOR"
    # pgvector: is the extension's shared lib installed on the server?
    AVAIL="$(psqlq "SELECT default_version FROM pg_available_extensions WHERE name='vector';")"
    INSTD="$(psqlq "SELECT extversion FROM pg_extension WHERE extname='vector';")"
    if [ -n "$INSTD" ]; then ok "pgvector" "installed (v$INSTD) in $PGDB"
    elif [ -n "$AVAIL" ]; then warn "pgvector" "available (v$AVAIL) but not yet CREATEd — alembic/migration will enable it"
    else fail "pgvector" "NOT available — install it (e.g. apt install postgresql-${SVMAJ}-pgvector) then CREATE EXTENSION vector"; fi
  else
    warn "pg auth" "no non-interactive auth as $PGUSER — set POSTGRES_PASSWORD (env or .env), then verify pgvector manually:"
    printf "          PGPASSWORD=… psql -h %s -p %s -U %s -d %s -tAc \"SELECT default_version FROM pg_available_extensions WHERE name='vector';\"\n" "$PGHOST" "$PGPORT" "$PGUSER" "$PGDB"
  fi
else
  warn "psql" "postgresql-client not installed — cannot verify version/pgvector remotely (apt install postgresql-client)"
  if [ "$PG_REACH" = 0 ] && have bash; then
    (exec 3<>"/dev/tcp/$PGHOST/$PGPORT") 2>/dev/null && { ok "pg port" "$PGHOST:$PGPORT open"; exec 3>&- 2>/dev/null; } || warn "pg port" "$PGHOST:$PGPORT not reachable"
  fi
fi

# =============================================================================
section "6. Redis  (optional — only if REDIS_URL is set)"
if [ -z "$REDIS_URL" ]; then
  ok "redis" "not configured (in-memory fallback; fine for single-instance)"
else
  RHOST="$(echo "$REDIS_URL" | sed -E 's#.*://([^:/@]+@)?([^:/]+).*#\2#')"
  RPORT="$(echo "$REDIS_URL" | grep -oE ':[0-9]+' | tail -1 | tr -d ':')"; RPORT="${RPORT:-6379}"
  if have redis-cli && redis-cli -u "$REDIS_URL" ping >/dev/null 2>&1; then ok "redis" "PONG ($RHOST:$RPORT)"
  elif (exec 3<>"/dev/tcp/$RHOST/$RPORT") 2>/dev/null; then ok "redis port" "$RHOST:$RPORT open"; exec 3>&- 2>/dev/null
  else warn "redis" "$RHOST:$RPORT not reachable — start Redis or clear REDIS_URL"; fi
fi

# =============================================================================
section "7. System libraries (ONNX Runtime / OpenCV)"
libfound() { ldconfig -p 2>/dev/null | grep -q "$1" || [ -e "/usr/lib/x86_64-linux-gnu/$1" ]; }
libfound libgomp.so.1 && ok "libgomp" "present (ORT OpenMP)" || warn "libgomp" "missing — apt install libgomp1"
libfound libGL.so.1   && ok "libGL" "present" || ok "libGL" "n/a (opencv-headless doesn't need it)"
libfound libglib-2.0.so && ok "libglib2.0" "present" || warn "libglib2.0" "missing — apt install libglib2.0-0 (opencv)"

# =============================================================================
section "8. Application bits"
if [ -f models/arcface_r100.onnx ] && [ -f models/scrfd_2.5g_bnkps.onnx ]; then
  ok "model files" "present ($(du -sh models 2>/dev/null | cut -f1))"
else
  warn "model files" "./models/*.onnx not here — copy them to the target (see scripts/download_models.md)"
fi
# app port free?
if have ss; then
  ss -ltn 2>/dev/null | grep -qE "[:.]${APP_PORT}\b" && warn "app port" "$APP_PORT already in use" || ok "app port" "$APP_PORT free"
elif have lsof; then
  lsof -iTCP:"$APP_PORT" -sTCP:LISTEN >/dev/null 2>&1 && warn "app port" "$APP_PORT in use" || ok "app port" "$APP_PORT free"
fi
# pip can reach PyPI (needed to install ~2 GB of GPU wheels)
if have curl; then
  curl -s -m 8 -o /dev/null -w '' https://pypi.org/simple/ 2>/dev/null && ok "pypi reachable" "for pip install" || warn "pypi reachable" "no PyPI access — plan an offline wheelhouse"
fi

# =============================================================================
printf "\n${B}=== Summary ===${N}\n"
printf "  ${G}PASS %d${N}   ${Y}WARN %d${N}   ${R}FAIL %d${N}\n" "$PASS" "$WARN" "$FAILN"
if [ "$FAILN" -gt 0 ]; then
  printf "${R}${B}NOT READY${N} — resolve the FAIL items above before deploying.\n"; exit 1
elif [ "$WARN" -gt 0 ]; then
  printf "${Y}${B}READY WITH WARNINGS${N} — review WARN items (GPU/Redis/optional).\n"; exit 0
else
  printf "${G}${B}READY${N} — all hard requirements satisfied.\n"; exit 0
fi
