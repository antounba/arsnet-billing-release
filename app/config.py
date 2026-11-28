"""Application configuration loaded from environment variables (.env)."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env", override=False)


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int(value: str | None, default: int) -> int:
    try:
        return int(value) if value not in (None, "") else default
    except ValueError:
        return default


class ConfigError(RuntimeError):
    """Raised when mandatory configuration is missing or invalid."""


class Settings:
    """Typed view on environment variables. Never log instances of this class."""

    def __init__(self) -> None:
        env = os.environ
        self.app_name: str = env.get("APP_NAME", "ARS NET Smart Billing")
        self.app_env: str = env.get("APP_ENV", "production").lower()
        self.debug: bool = _bool(env.get("APP_DEBUG"), False)
        self.base_url: str = env.get("APP_BASE_URL", "http://localhost:8000").rstrip("/")
        self.timezone: str = env.get("APP_TIMEZONE", "Asia/Jakarta")

        # Secrets (mandatory)
        self.secret_key: str = env.get("APP_SECRET_KEY", "")
        self.encryption_key: str = env.get("APP_ENCRYPTION_KEY", "")

        # Session
        self.session_cookie_name: str = env.get("SESSION_COOKIE_NAME", "arsnet_session")
        self.session_max_age: int = _int(env.get("SESSION_MAX_AGE"), 60 * 60 * 12)
        self.session_https_only: bool = _bool(env.get("SESSION_HTTPS_ONLY"), False)

        # Database / storage
        data_dir = Path(env.get("DATA_DIR", str(BASE_DIR / "data")))
        self.data_dir: Path = data_dir
        self.database_path: Path = Path(env.get("DATABASE_PATH", str(data_dir / "arsnet.db")))
        self.backup_dir: Path = Path(env.get("BACKUP_DIR", str(BASE_DIR / "backups")))
        self.log_dir: Path = Path(env.get("LOG_DIR", str(BASE_DIR / "logs")))
        self.backup_retention_days: int = _int(env.get("BACKUP_RETENTION_DAYS"), 14)

        # Login rate limit
        self.login_max_attempts: int = _int(env.get("LOGIN_MAX_ATTEMPTS"), 5)
        self.login_window_seconds: int = _int(env.get("LOGIN_WINDOW_SECONDS"), 300)

        # Initial admin (only used when the users table is empty)
        self.initial_admin_username: str = env.get("INITIAL_ADMIN_USERNAME", "")
        self.initial_admin_password: str = env.get("INITIAL_ADMIN_PASSWORD", "")

        # Business identity
        self.company_name: str = env.get("COMPANY_NAME", "ARS NET")
        self.customer_code_prefix: str = env.get("CUSTOMER_CODE_PREFIX", "RTN")

        # Scheduler
        self.scheduler_enabled: bool = _bool(env.get("SCHEDULER_ENABLED"), True)

        # Integrations (Stage 2+) - empty by default until configured
        self.mikrotik_simulation: bool = _bool(env.get("MIKROTIK_SIMULATION"), False)
        self.mikrotik_timeout: int = _int(env.get("MIKROTIK_TIMEOUT"), 5)

        self.fonnte_token: str = env.get("FONNTE_TOKEN", "")
        self.fonnte_api_url: str = env.get("FONNTE_API_URL", "https://api.fonnte.com/send")

        self.telegram_bot_token: str = env.get("TELEGRAM_BOT_TOKEN", "")
        self.telegram_webhook_secret: str = env.get("TELEGRAM_WEBHOOK_SECRET", "")

        self.payment_provider: str = env.get("PAYMENT_PROVIDER", "midtrans").lower()
        self.midtrans_server_key: str = env.get("MIDTRANS_SERVER_KEY", "")
        self.midtrans_is_production: bool = _bool(env.get("MIDTRANS_IS_PRODUCTION"), False)
        self.xendit_secret_key: str = env.get("XENDIT_SECRET_KEY", "")
        self.xendit_callback_token: str = env.get("XENDIT_CALLBACK_TOKEN", "")

        self.llm_api_base: str = env.get("LLM_API_BASE", "").rstrip("/")
        self.llm_api_key: str = env.get("LLM_API_KEY", "")
        self.llm_model: str = env.get("LLM_MODEL", "gpt-4o-mini")

        # Licensing & hidden GitHub auto-updater (NEVER exposed to UI/logs)
        self.license_signing_secret: str = env.get("LICENSE_SIGNING_SECRET", "")
        self.update_github_repo: str = env.get("UPDATE_GITHUB_REPO", "").strip()
        self.update_github_branch: str = env.get("UPDATE_GITHUB_BRANCH", "main").strip() or "main"
        self.update_github_token: str = env.get("UPDATE_GITHUB_TOKEN", "").strip()

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.database_path.as_posix()}"

    @property
    def is_testing(self) -> bool:
        return self.app_env == "testing"

    def validate(self) -> None:
        problems: list[str] = []
        if len(self.secret_key) < 32:
            problems.append("APP_SECRET_KEY wajib diisi (minimal 32 karakter).")
        if not self.encryption_key:
            problems.append("APP_ENCRYPTION_KEY wajib diisi (Fernet key).")
        else:
            try:
                from cryptography.fernet import Fernet

                Fernet(self.encryption_key.encode())
            except Exception:  # noqa: BLE001
                problems.append("APP_ENCRYPTION_KEY bukan Fernet key yang valid.")
        if problems:
            raise ConfigError(
                "Konfigurasi belum lengkap:\n- "
                + "\n- ".join(problems)
                + "\nJalankan: python -m app.cli init-env  (membuat .env dengan key acak)"
            )

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.database_path.parent, self.backup_dir, self.log_dir):
            d.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    return Settings()
