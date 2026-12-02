"""Application configuration via Pydantic Settings (12-factor, env-driven)."""
from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, PostgresDsn, computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Centralised, validated settings. Loaded once and cached."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # ---- Application ----
    APP_NAME: str = "Face Recognition System"
    ENVIRONMENT: Literal["development", "staging", "production"] = "development"
    DEBUG: bool = False
    API_V1_PREFIX: str = "/api/v1"
    LOG_LEVEL: str = "INFO"
    LOG_JSON: bool = False

    # ---- Database ----
    POSTGRES_USER: str = "face"
    POSTGRES_PASSWORD: str = "face_password"
    POSTGRES_DB: str = "facedb"
    POSTGRES_HOST: str = "db"
    POSTGRES_PORT: int = 5432
    DB_POOL_SIZE: int = 20
    DB_MAX_OVERFLOW: int = 10
    DB_ECHO: bool = False

    # ---- Redis (distributed state for multi-worker / multi-replica) ----
    # When set (e.g. redis://redis:6379/0) the bulk-import job store and the
    # per-key rate limiters share state across workers, so the app can run with
    # --workers N and behind a load balancer. Empty -> per-worker in-process
    # fallback (correct only for a single worker).
    REDIS_URL: str = ""

    # ---- Security ----
    JWT_SECRET_KEY: str = Field(min_length=32)
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    RATE_LIMIT: str = "100/minute"
    EXTERNAL_RATE_LIMIT: str = "60/minute"   # per-API-key limit for /external/search
    ENROLL_RATE_LIMIT: str = "3000/minute"   # per-IP limit for /faces/enroll (client bulk import loops it)

    # ---- Recognition models ----
    # Relative paths resolve from the working dir (project root locally, /app in
    # Docker where ./models is mounted to /app/models) — consistent in both.
    DETECTOR_MODEL_PATH: str = "./models/scrfd_2.5g_bnkps.onnx"
    ARCFACE_MODEL_PATH: str = "./models/arcface_r100.onnx"
    ONNX_PROVIDERS: str = "CUDAExecutionProvider,CPUExecutionProvider"
    DETECTION_INPUT_SIZE: int = 640
    DETECTION_THRESHOLD: float = 0.5
    DETECTION_NMS_THRESHOLD: float = 0.4
    RECOGNITION_THRESHOLD: float = 0.35
    MIN_FACE_SIZE: int = 40

    # ---- Encryption at rest (PII + biometric thumbnails) ----
    # One or more AES-256 keys as "kid:base64key" entries, comma-separated. The
    # active key id signs new writes; older keys stay loaded so rotated data is
    # still decryptable. Generate a key:
    #   python -c "import secrets,base64;print('k1:'+base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"
    ENCRYPTION_KEYS: str = ""
    ENCRYPTION_ACTIVE_KID: str = ""
    # Separate HMAC key for deterministic blind indexes (equality lookups over
    # encrypted external_id / full_name). MUST differ from the encryption keys.
    BLIND_INDEX_KEY: str = ""

    # ---- Privacy / data lifecycle ----
    # Default retention horizon for a person's biometric data, in days. 0 = keep
    # until explicit erasure. A positive value lets the retention sweep crypto-
    # shred records past their horizon (GDPR storage-limitation principle).
    DATA_RETENTION_DAYS: int = 0
    # When true, enrollment requires consent_status == "granted".
    REQUIRE_CONSENT: bool = False

    # ---- 3rd-party OAuth2 client-credentials ----
    # Short-lived bearer tokens minted at /oauth/token for machine clients.
    OAUTH_TOKEN_EXPIRE_MINUTES: int = 15
    OAUTH_DEFAULT_SCOPES: str = "identify"  # scopes a client gets if none specified

    # ---- Audit ----
    # Tamper-evident audit chain. The genesis link hashes against this seed.
    AUDIT_CHAIN_SEED: str = "genesis"

    # ---- Search ----
    SEARCH_TOP_K: int = 10
    HNSW_EF_SEARCH: int = 80

    # ---- Bulk import ----
    IMPORT_BATCH_SIZE: int = 32
    IMPORT_MAX_WORKERS: int = 4

    @computed_field  # type: ignore[prop-decorator]
    @property
    def redis_enabled(self) -> bool:
        return bool(self.REDIS_URL)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def oauth_default_scopes_list(self) -> list[str]:
        return [s.strip() for s in self.OAUTH_DEFAULT_SCOPES.split(",") if s.strip()]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def onnx_providers_list(self) -> list[str]:
        return [p.strip() for p in self.ONNX_PROVIDERS.split(",") if p.strip()]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def database_url(self) -> str:
        """Async SQLAlchemy DSN (asyncpg driver)."""
        return str(
            PostgresDsn.build(
                scheme="postgresql+asyncpg",
                username=self.POSTGRES_USER,
                password=self.POSTGRES_PASSWORD,
                host=self.POSTGRES_HOST,
                port=self.POSTGRES_PORT,
                path=self.POSTGRES_DB,
            )
        )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def sync_database_url(self) -> str:
        """Sync DSN used by Alembic migrations."""
        return self.database_url.replace("postgresql+asyncpg", "postgresql+psycopg2")


@lru_cache
def get_settings() -> Settings:
    """Cached settings accessor — import this everywhere."""
    return Settings()  # type: ignore[call-arg]


settings = get_settings()
