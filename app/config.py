"""Application configuration using pydantic-settings."""

import logging
from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_SECRET_LENGTH = 32

# Values copied from docs / .env.example / tutorials. Matched as
# lowercase substrings.
_PLACEHOLDER_MARKERS = (
    "change-this",
    "change_this",
    "changeme",
    "change-me",
    "your-random",
    "your-secret",
    "your_secret",
    "placeholder",
    "replace-me",
    "example",
    "dev-secret",
    "test-secret",
    "insecure",
)


class UnsafeConfigError(RuntimeError):
    """Raised at import time when a deployed instance is misconfigured.

    Deliberately not a ValueError: pydantic would wrap that in a
    ValidationError whose message echoes the input values (secrets and the
    database URL) into the deploy logs."""


def is_placeholder_secret(value: str) -> bool:
    lowered = value.strip().lower()
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        return True
    # "aaaa…", "0000…" and the like
    return len(set(lowered)) <= 2


def check_secrets(app_secret: str | None, jwt_secret: str | None) -> list[str]:
    """Problems with APP_SECRET_KEY / JWT_SECRET_KEY for a deployed instance
    (empty list = fine). Never includes the values themselves."""
    problems: list[str] = []
    for name, value in (("APP_SECRET_KEY", app_secret), ("JWT_SECRET_KEY", jwt_secret)):
        if not value or not value.strip():
            problems.append(f"{name} is missing")
        elif len(value.strip()) < MIN_SECRET_LENGTH:
            problems.append(f"{name} is shorter than {MIN_SECRET_LENGTH} characters")
        elif is_placeholder_secret(value):
            problems.append(f"{name} is a placeholder value")
    if app_secret and jwt_secret and app_secret.strip() == jwt_secret.strip():
        problems.append("JWT_SECRET_KEY must differ from APP_SECRET_KEY")
    return problems


def check_wa_flags(app_env: str, wa_dispatch_in_web: bool) -> list[str]:
    """Problems with the WhatsApp orchestrator flags (empty list = fine).

    ``WA_DISPATCH_IN_WEB`` runs the inbound/outbound dispatchers inside the
    web process: a development convenience only. In production the worker
    service owns them (several web replicas would multiply dispatchers and
    tie WhatsApp delivery to request-serving processes)."""
    problems: list[str] = []
    if wa_dispatch_in_web and app_env == "production":
        problems.append(
            "WA_DISPATCH_IN_WEB=true is not allowed with APP_ENV=production "
            "(the worker service runs the WhatsApp dispatchers)"
        )
    return problems


def check_llm_provider(app_env: str, provider: str, railway_environment: str | None,
                       wa_pipeline_v2: bool) -> list[str]:
    """Problems with ``WA_LLM_PROVIDER`` (design §21, empty list = fine).

    ``ollama`` (a local model server) is a development tool only: refused
    unless APP_ENV=development on a machine that is not a Railway service,
    and only with the v2 pipeline (the legacy bot talks to Anthropic
    directly)."""
    problems: list[str] = []
    if provider == "ollama":
        if app_env != "development" or railway_environment:
            problems.append(
                "WA_LLM_PROVIDER=ollama is only allowed in local development "
                "(APP_ENV=development, not on Railway)"
            )
        if not wa_pipeline_v2:
            problems.append("WA_LLM_PROVIDER=ollama needs WA_PIPELINE_V2=true")
    return problems


_FERNET_HINT = (
    "Generate one with: python -c \"from cryptography.fernet import Fernet; "
    "print(Fernet.generate_key().decode())\""
)


def check_encryption_keys(current: str | None, old_keys: str | None) -> list[str]:
    """Format problems with SETTINGS_ENCRYPTION_KEY / _OLD_KEYS (never the
    values themselves). Missing is not a problem here."""
    from app.utils.settings_crypto import SettingsKeyError, parse_old_keys, validate_key

    problems: list[str] = []
    if current and current.strip():
        try:
            validate_key(current, "SETTINGS_ENCRYPTION_KEY")
        except SettingsKeyError as e:
            problems.append(str(e))
    for i, key in enumerate(parse_old_keys(old_keys), start=1):
        try:
            validate_key(key, f"SETTINGS_ENCRYPTION_OLD_KEYS entry {i}")
        except SettingsKeyError as e:
            problems.append(str(e))
    return problems


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    app_name: str = "ClassUp"
    app_env: Literal["development", "staging", "production"] = "development"
    app_secret_key: str
    app_base_url: str = "http://localhost:8000"
    app_debug: bool = False
    app_log_level: str = "INFO"
    # Page fade + prefetch-on-touch (speed plan rollback switch)
    ui_speculation_enabled: bool = True
    # Parent screens swap only the page content on a tap (app-like, no
    # reload of header / tab bar). Rollback switch: UI_PAGE_SWAP_ENABLED=false
    ui_page_swap_enabled: bool = True
    # Styles: "built" = prebuilt, hashed app/static/css/tailwind.css (falls
    # back to the CDN if the file was not built); "cdn" = the old in-browser
    # Tailwind build. Rollback switch for one release (speed plan WP4).
    tailwind_mode: Literal["built", "cdn"] = "built"

    @field_validator("tailwind_mode", mode="before")
    @classmethod
    def _normalize_tailwind_mode(cls, v):
        return v.strip().lower() if isinstance(v, str) else v

    @field_validator("app_env", mode="before")
    @classmethod
    def _normalize_app_env(cls, v):
        """Strip whitespace + lowercase — Railway env vars can sneak in a
        trailing space that would otherwise fail the Literal check."""
        if isinstance(v, str):
            return v.strip().lower()
        return v

    @model_validator(mode="after")
    def _clamp_access_token_lifetime(self):
        """Deployed environments never issue access tokens longer than the
        cap, even if an old JWT_ACCESS_TOKEN_EXPIRE_MINUTES=1440 is still
        set on the host."""
        if self.app_env != "development":
            self.jwt_access_token_expire_minutes = min(
                self.jwt_access_token_expire_minutes,
                self.jwt_access_token_max_minutes,
            )
        return self

    @property
    def forwarded_allow_ips_list(self) -> list[str] | str:
        """Value for uvicorn's ProxyHeadersMiddleware ``trusted_hosts``."""
        raw = (self.forwarded_allow_ips or "").strip()
        if raw == "*":
            return "*"
        return [h.strip() for h in raw.split(",") if h.strip()] or ["127.0.0.1"]

    @field_validator("app_base_url", mode="before")
    @classmethod
    def _normalize_app_base_url(cls, v):
        """Strip whitespace + trailing slash from the base URL so email
        links don't double-slash or contain hidden whitespace."""
        if isinstance(v, str):
            return v.strip().rstrip("/")
        return v

    @field_validator("app_log_level", mode="before")
    @classmethod
    def _normalize_app_log_level(cls, v):
        """Strip whitespace + uppercase. Accepts 'info', 'INFO ', etc."""
        if isinstance(v, str):
            return v.strip().upper()
        return v

    # Observability
    # "text" = key=value lines; "json" = one JSON object per line.
    log_format: Literal["text", "json"] = "text"
    # Sentry is only switched on when a DSN is set.
    sentry_dsn: str | None = None
    sentry_traces_sample_rate: float = 0.0
    # Set by Railway on every deployed service; used to refuse a deployed
    # start without an explicit APP_ENV.
    railway_environment: str | None = None

    @field_validator("log_format", mode="before")
    @classmethod
    def _normalize_log_format(cls, v):
        return v.strip().lower() if isinstance(v, str) else v

    # Database
    database_url: str
    # Per process. Web runs WEB_CONCURRENCY (2) uvicorn workers, each with its
    # own pool: 2 x (10 + 5) = 30 connections, plus the worker's 15, stays
    # well under Railway Postgres' default max_connections=100.
    database_pool_size: int = 10
    database_max_overflow: int = 5
    database_pool_timeout: int = 10  # seconds to wait for a free connection
    database_pool_recycle: int = 1800  # seconds; drop connections older than this
    # Server-side timeouts (milliseconds, 0 = off), sent as asyncpg
    # server_settings on every connection.
    database_statement_timeout_ms: int = 30_000
    database_worker_statement_timeout_ms: int = 300_000
    database_lock_timeout_ms: int = 10_000
    database_idle_in_transaction_timeout_ms: int = 60_000
    # Row-level security (F-08). True: every transaction sets
    # app.tenant_id / app.bypass_rls (app/utils/rls.py), so the RLS policies
    # bind once DATABASE_URL is the restricted classup_app role. Flip both
    # together (docs/deploy-checklist.md).
    db_rls_enforce: bool = False
    # Owner connection for Alembic when DATABASE_URL is the restricted role
    # (DDL needs the owner). Unset: Alembic uses DATABASE_URL.
    database_migration_url: str | None = None

    # Redis (optional for local dev)
    redis_url: str | None = None

    # JWT Authentication
    jwt_secret_key: str | None = None
    jwt_algorithm: str = "HS256"
    # Access tokens are short-lived (F-09). The web app refreshes them
    # silently from the HttpOnly refresh cookie (AuthMiddleware), so users
    # are not logged out every hour. Staging/production clamp this to
    # ``jwt_access_token_max_minutes`` even if the env var says more.
    jwt_access_token_expire_minutes: int = 60
    jwt_access_token_max_minutes: int = 60
    jwt_refresh_token_expire_days: int = 30
    # Parents stay signed in on their own phone: always "remembered", for
    # this many days, sliding (each silent refresh starts the period again).
    jwt_parent_refresh_token_expire_days: int = Field(90, ge=1, le=365)
    # Refresh token lifetime when "remember me" is NOT ticked (sliding).
    jwt_session_refresh_hours: int = 24
    # iss / aud claims on every token we issue. Tokens without them
    # (issued before the rollout) are accepted until they expire.
    jwt_issuer: str = "classup"
    jwt_audience: str = "classup-app"
    # A rotated refresh token presented again within this many seconds
    # gets the same new pair back (parallel requests from one browser);
    # after that, a reuse revokes every session of the user.
    jwt_refresh_reuse_grace_seconds: int = 30
    # How long AuthMiddleware trusts a cached users.token_version.
    token_version_cache_seconds: int = 60

    # Android / iOS app (docs/mobile-architecture-assessment.md §4). Off by
    # default: with it off the app endpoints 404 and login behaves exactly
    # as for the browser.
    mobile_app_enabled: bool = False
    # Installation signatures: allowed clock skew; nonces are kept for 2x.
    mobile_signature_skew_seconds: int = 120
    # One-time code the app hands its web view to start a cookie session.
    mobile_exchange_code_ttl_seconds: int = 30
    # How long AuthMiddleware trusts a cached "device session still active".
    mobile_session_cache_seconds: int = 60
    # Firebase service account (the whole JSON file) for app push. Empty =
    # no app pushes. Set only in Railway variables, never in the repo.
    fcm_service_account_json: str = ""

    # Apple push (APNs, token auth) for the iPhone app. Empty key = no
    # iPhone pushes. The .p8 key text lives only in Railway variables.
    apns_key_p8: str = ""
    apns_key_id: str = ""
    apns_team_id: str = ""
    apns_topic: str = "za.co.classup.app.staging"  # the app's bundle id

    # Login throttling (F-10): this many failed passwords (or MFA codes)
    # for one account inside the window locks it for lock_seconds.
    login_lockout_threshold: int = 10
    login_lockout_window_seconds: int = 900
    login_lockout_seconds: int = 900

    # Proxy trust (F-10). Comma-separated IPs / CIDRs whose
    # X-Forwarded-For / X-Forwarded-Proto we believe. Railway does not
    # publish its edge proxy range (staff advise "*"), so "*" is the
    # default; the rate-limit key then comes from ``client_ip_header``
    # (Railway's edge overwrites X-Real-IP) or the rightmost
    # X-Forwarded-For hop, never the leftmost client-supplied value.
    forwarded_allow_ips: str = "*"
    client_ip_header: str = "x-real-ip"

    # Cloudflare R2
    r2_account_id: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_bucket_name: str = "classup-files"
    r2_public_url: str | None = None
    # Where uploaded files live. "auto": Cloudflare R2, except local
    # development without R2 credentials, which saves to ``local_file_dir``
    # on this machine. "local" is refused on deployed services.
    file_storage: Literal["auto", "r2", "local"] = "auto"
    local_file_dir: str = ".local-files"

    # Email (fallback defaults, SMTP config is stored in DB)
    email_from_address: str = "notifications@classup.co.za"
    email_from_name: str = "ClassUp"

    # WhatsApp (Meta Cloud API)
    whatsapp_api_url: str = "https://graph.facebook.com/v21.0"
    whatsapp_phone_number_id: str = ""
    whatsapp_access_token: str = ""
    whatsapp_verify_token: str = ""
    whatsapp_business_account_id: str = ""
    # The business number parents message (e.g. +27 21 555 0100). Used for
    # the wa.me "Connect WhatsApp" button. Env fallback only; the DB value
    # from /admin/whatsapp-settings (or the webhook metadata) wins.
    whatsapp_display_phone_number: str = ""
    # Meta app secret used to verify X-Hub-Signature-256 on the inbound
    # webhook. Env fallback only; the DB value from /admin/whatsapp-settings
    # wins. Deliberately NOT shared with APP_SECRET_KEY.
    whatsapp_app_secret: str = ""

    # WhatsApp AI orchestrator (docs/wa-orchestrator-contracts.md).
    # WA_PIPELINE_V2: gateway -> Postgres queue -> dispatchers; off keeps
    # the current pipeline exactly. WA_DISPATCH_IN_WEB: development only,
    # runs both dispatchers as web lifespan tasks (refused in production).
    wa_pipeline_v2: bool = False
    wa_dispatch_in_web: bool = False
    # WA_ANSWER_MODES (design §10.5, P1): the composer derives an answer
    # mode per AI turn (DATA / KNOWLEDGE / MIXED / CONVERSATIONAL /
    # NO_ANSWER), enforces its prose limits and the citation rule. False
    # restores the previous composer rules exactly.
    wa_answer_modes: bool = True
    # School knowledge (design §9.3, K2): Word (.docx) uploads. Off refuses
    # DOCX at upload (rollback switch); PDFs and versions already uploaded
    # are unaffected.
    knowledge_docx_enabled: bool = True
    # Capacity (design §12.5, decision D-2): turns run at once by the
    # inbound dispatcher, sends at once by the outbound dispatcher, per
    # worker process. Bounds and their relation to the DB pool are checked
    # in app/services/wa_bot/timing.py. The worker service sets
    # DATABASE_POOL_SIZE=20 / DATABASE_MAX_OVERFLOW=10 to match.
    wa_turn_concurrency: int = Field(8, ge=1, le=20)
    wa_send_concurrency: int = Field(10, ge=1, le=20)
    # LLM provider for the AI engine (design §21). "ollama" = a local model
    # server, for development and model evaluation only (refused anywhere
    # else, see check_llm_provider); production always uses "anthropic".
    wa_llm_provider: Literal["anthropic", "ollama"] = "anthropic"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen3:4b"
    ollama_num_ctx: int = Field(8192, ge=2048, le=131072)
    ollama_timeout_s: float = Field(60.0, gt=0, le=600)
    # Development only: the AI loop's time limit when the provider is ollama
    # (Anthropic always gets 30 s). Small local GPUs need longer to show what
    # a model would answer; capped below the 90 s turn deadline. Above 55 s
    # also raise database_idle_in_transaction_timeout_ms (the turn's
    # transaction stays open while the model runs; the simulator does).
    ollama_loop_timeout_s: float = Field(30.0, gt=0, le=80)
    # auto = think when the model reports the "thinking" capability.
    ollama_think: Literal["auto", "on", "off"] = "auto"
    # Development only: append one JSON line per model call (tool calls,
    # tokens, timings) here, for the webhook simulator's reports.
    ollama_trace_file: str | None = None

    # Paystack
    paystack_secret_key: str = ""
    paystack_public_key: str = ""
    paystack_webhook_secret: str = ""
    paystack_base_url: str = "https://api.paystack.co"

    # Encryption at rest for secret fields in system_settings (F-15).
    # Fernet key; required on deployed instances. Retired keys go in
    # SETTINGS_ENCRYPTION_OLD_KEYS (comma-separated, decrypt only) during
    # a rotation. See app/utils/settings_crypto.py.
    settings_encryption_key: str | None = None
    settings_encryption_old_keys: str = ""

    # Defaults
    default_language: str = "en"
    supported_languages: str = "en,af"
    max_upload_size_mb: int = 10
    # Bulk import (CSV / enrollment xlsx): file size and data-row caps,
    # enforced while the body streams in (audit F-19).
    max_import_size_mb: int = 5
    max_import_rows: int = 5000
    invitation_code_expiry_days: int = 7

    @model_validator(mode="after")
    def _fail_safe_for_deployed(self):
        """Refuse to start a deployed instance with unsafe settings.

        "Deployed" = APP_ENV production/staging, or running on Railway.
        Local development and the test suite (APP_ENV=development, no
        RAILWAY_ENVIRONMENT) are unaffected.
        """
        if self.railway_environment and "app_env" not in self.model_fields_set:
            raise UnsafeConfigError(
                "APP_ENV is not set but RAILWAY_ENVIRONMENT is: set APP_ENV=production "
                "(or staging) on this Railway service. Refusing to start with "
                "development defaults on a deployed service."
            )
        key_problems = check_encryption_keys(
            self.settings_encryption_key, self.settings_encryption_old_keys
        )
        if key_problems:
            # A malformed key is a typo everywhere, development included.
            raise UnsafeConfigError("; ".join(key_problems) + ". " + _FERNET_HINT)
        wa_problems = check_wa_flags(self.app_env, self.wa_dispatch_in_web)
        wa_problems += check_llm_provider(self.app_env, self.wa_llm_provider,
                                          self.railway_environment, self.wa_pipeline_v2)
        if wa_problems:
            raise UnsafeConfigError("; ".join(wa_problems))
        if not self.is_deployed:
            return self

        problems = check_secrets(self.app_secret_key, self.jwt_secret_key)
        if problems:
            raise UnsafeConfigError(
                f"Unsafe secrets for APP_ENV={self.app_env}: " + "; ".join(problems)
                + ". Generate each with: python -c \"import secrets; "
                "print(secrets.token_hex(32))\""
            )
        if self.file_storage == "local":
            raise UnsafeConfigError(
                f"FILE_STORAGE=local for APP_ENV={self.app_env}: saving uploads to the "
                "server's disk is for local development only; use R2."
            )
        if not (self.settings_encryption_key or "").strip():
            raise UnsafeConfigError(
                f"SETTINGS_ENCRYPTION_KEY is missing for APP_ENV={self.app_env}: "
                "secrets in system_settings are encrypted with it. " + _FERNET_HINT
            )
        if self.app_debug and self.app_env in ("production", "staging"):
            logging.getLogger("app.config").warning(
                "APP_DEBUG=true ignored: debug is forced off when APP_ENV=%s", self.app_env
            )
            self.app_debug = False
        return self

    @property
    def is_deployed(self) -> bool:
        """Production, staging, or any Railway service."""
        return self.app_env in ("production", "staging") or bool(self.railway_environment)

    @property
    def docs_enabled(self) -> bool:
        """/api/docs, /api/redoc, /api/openapi.json: debug only, never deployed."""
        return self.app_debug and not self.is_deployed

    @property
    def sql_echo(self) -> bool:
        """SQL statement echo: debug only, never deployed."""
        return self.app_debug and not self.is_deployed

    @property
    def effective_jwt_secret(self) -> str:
        """Get the JWT secret key, falling back to app secret key."""
        return self.jwt_secret_key or self.app_secret_key

    @property
    def is_development(self) -> bool:
        """Check if running in development mode."""
        return self.app_env == "development"

    @property
    def async_database_url(self) -> str:
        """Get database URL with asyncpg driver for async SQLAlchemy."""
        url = self.database_url
        # Convert postgresql:// to postgresql+asyncpg://
        if url.startswith("postgresql://"):
            url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
        elif url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql+asyncpg://", 1)
        return url

    @property
    def sync_database_url(self) -> str:
        """Get database URL with psycopg2 driver for sync operations (Alembic).

        Uses DATABASE_MIGRATION_URL (the table owner) when set.
        """
        url = self.database_migration_url or self.database_url
        # Convert to standard postgresql:// format
        if url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql://", 1)
        # Remove any async driver specification
        if "+asyncpg" in url:
            url = url.replace("+asyncpg", "", 1)
        return url

    @property
    def is_production(self) -> bool:
        """Check if running in production mode."""
        return self.app_env == "production"

    @property
    def supported_languages_list(self) -> list[str]:
        """Get supported languages as a list."""
        return [lang.strip() for lang in self.supported_languages.split(",")]

    @property
    def max_upload_size_bytes(self) -> int:
        """Get max upload size in bytes."""
        return self.max_upload_size_mb * 1024 * 1024

    @property
    def max_import_size_bytes(self) -> int:
        return self.max_import_size_mb * 1024 * 1024

    @property
    def max_request_body_bytes(self) -> int:
        """Cap on any request body: one upload plus 1 MB for form fields
        and multipart framing (every upload endpoint takes one file)."""
        return (self.max_upload_size_mb + 1) * 1024 * 1024

    @property
    def r2_configured(self) -> bool:
        """R2 credentials are filled in (not empty, not the .env.example text)."""
        account = (self.r2_account_id or "").strip()
        return bool(account and self.r2_access_key_id.strip()
                    and not account.lower().startswith("your-"))

    @property
    def local_file_storage(self) -> bool:
        """Save uploads on this machine instead of R2 (development only)."""
        if self.is_deployed:
            return False
        if self.file_storage == "local":
            return True
        return self.file_storage == "auto" and not self.r2_configured

    @property
    def r2_endpoint_url(self) -> str:
        """Get the R2 endpoint URL."""
        return f"https://{self.r2_account_id}.r2.cloudflarestorage.com"

    @property
    def redis_available(self) -> bool:
        """Check if Redis is configured."""
        return bool(self.redis_url)


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()


# Global settings instance
settings = get_settings()
