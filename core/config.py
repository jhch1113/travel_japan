"""Application settings and secret-safe configuration loader."""

from __future__ import annotations

from pathlib import Path
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppSettings(BaseSettings):
    """Environment-backed configuration with secret masking."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    stayfinder_mode: str = Field(default="public_api", alias="STAYFINDER_MODE")

    # Stage 1 API credentials (wrapped in SecretStr to prevent accidental logging)
    rakuten_app_id: SecretStr | None = Field(default=None, alias="RAKUTEN_APP_ID")
    rakuten_access_key: SecretStr | None = Field(default=None, alias="RAKUTEN_ACCESS_KEY")
    rakuten_affiliate_id: str | None = Field(default=None, alias="RAKUTEN_AFFILIATE_ID")
    serpapi_api_key: SecretStr | None = Field(default=None, alias="SERPAPI_API_KEY")

    # Pricing & currency
    jpy_to_krw_rate: float = Field(
        default=8.31, gt=0, alias="STAYFINDER_JPY_TO_KRW_RATE"
    )

    # Local SQLite caches
    cache_db_path: Path = Field(
        default=Path(".cache/stayfinder_cache.sqlite"),
        alias="STAYFINDER_CACHE_DB_PATH",
    )
    cache_ttl_seconds: int = Field(
        default=21600, ge=0, alias="STAYFINDER_CACHE_TTL_SECONDS"
    )
    flight_cache_ttl_seconds: int = Field(
        default=3600, ge=0, alias="STAYFINDER_FLIGHT_CACHE_TTL_SECONDS"
    )
    overpass_ttl_seconds: int = Field(
        default=2592000, ge=0, alias="STAYFINDER_OVERPASS_TTL_SECONDS"
    )

    # OSM Overpass endpoint
    overpass_api_url: str = Field(
        default="https://overpass-api.de/api/interpreter",
        alias="OVERPASS_API_URL",
    )

    # Stage 2 local browser profiles
    browser_profile_dir: Path = Field(
        default=Path(".browser_profile"),
        alias="STAYFINDER_BROWSER_PROFILE_DIR",
    )

    @property
    def has_rakuten_key(self) -> bool:
        return bool(self.rakuten_app_id and self.rakuten_app_id.get_secret_value().strip())

    @property
    def has_serpapi_key(self) -> bool:
        return bool(self.serpapi_api_key and self.serpapi_api_key.get_secret_value().strip())

    def get_rakuten_app_id(self) -> str | None:
        if not self.has_rakuten_key or self.rakuten_app_id is None:
            return None
        return self.rakuten_app_id.get_secret_value().strip()

    def get_rakuten_access_key(self) -> str | None:
        if not self.rakuten_access_key:
            return None
        val = self.rakuten_access_key.get_secret_value().strip()
        return val or None

    def get_serpapi_key(self) -> str | None:
        if not self.has_serpapi_key or self.serpapi_api_key is None:
            return None
        return self.serpapi_api_key.get_secret_value().strip()

    def safe_diagnostic_summary(self) -> dict[str, object]:
        """Return diagnostic dictionary guaranteed never to contain secret values."""
        return {
            "mode": self.stayfinder_mode,
            "rakuten_configured": self.has_rakuten_key,
            "serpapi_configured": self.has_serpapi_key,
            "jpy_to_krw_rate": self.jpy_to_krw_rate,
            "cache_db_path": str(self.cache_db_path),
            "cache_ttl_seconds": self.cache_ttl_seconds,
            "browser_profile_dir": str(self.browser_profile_dir),
        }


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def get_settings() -> AppSettings:
    """Load current application settings from cwd `.env`, falling back to project-root `.env`."""
    if Path(".env").exists():
        return AppSettings()
    root_env = PROJECT_ROOT / ".env"
    if root_env.exists():
        return AppSettings(_env_file=root_env)  # type: ignore[call-arg]
    return AppSettings()
