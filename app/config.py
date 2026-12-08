from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Settings:
    data_api_url: str = "http://127.0.0.1:8001"
    ml_service_url: str = "http://127.0.0.1:8002"
    request_timeout_seconds: float = 10.0
    forecast_cache_dir: Path = PROJECT_ROOT / "forecast_cache"
    forecast_stale_after_minutes: float = 30.0
    forecast_expire_after_minutes: float = 120.0
    shadow_journal_path: Path | None = PROJECT_ROOT.parent / "ionoscope-ml-service" / "shadow_data" / "shadow.sqlite3"
    history_hours: int = 24
    cors_origins: tuple[str, ...] = ("http://localhost:4200",)
    llm_url: str = ""
    llm_service_url: str = ""
    llm_model: str = ""
    llm_api_key: str = ""
    llm_timeout_seconds: float = 60.0
    require_active_stations: bool = False
    space_weather_enabled: bool = False
    p533_binary: str = '/opt/itur/bin/ITURHFProp'
    p533_data_dir: str = '/opt/itur/data'
    auth_db_path: Path = Path("/app/auth/users.db")
    cookie_secure: bool = True
    public_url: str = ""
    key_secret: str = field(default="", repr=False)


def get_settings() -> Settings:
    return Settings(
        key_secret=os.getenv("IONOSCOPE_KEY_SECRET", ""),
        auth_db_path=Path(os.getenv("IONOSCOPE_AUTH_DB_PATH", str(Settings.auth_db_path))),
        cookie_secure=os.getenv("IONOSCOPE_COOKIE_SECURE", "true").lower() != "false",
        public_url=os.getenv("IONOSCOPE_PUBLIC_URL", "").strip().rstrip("/"),
        shadow_journal_path=Path(os.getenv("IONOSCOPE_FORECAST_SHADOW_DB", str(Settings.shadow_journal_path))) if os.getenv("IONOSCOPE_FORECAST_SHADOW_DB", str(Settings.shadow_journal_path)) else None,
        history_hours=max(1, min(168, int(os.getenv("IONOSCOPE_HISTORY_HOURS", "24")))),
        cors_origins=tuple(x.strip() for x in os.getenv("IONOSCOPE_CORS_ORIGINS", "http://localhost:4200").split(",") if x.strip()),
        llm_url=os.getenv("IONOSCOPE_LLM_URL", ""),
        llm_service_url=os.getenv("IONOSCOPE_LLM_SERVICE_URL", "").rstrip('/'),
        llm_model=os.getenv("IONOSCOPE_LLM_MODEL", ""),
        llm_api_key=os.getenv("IONOSCOPE_LLM_API_KEY", ""),
        llm_timeout_seconds=float(os.getenv("IONOSCOPE_LLM_TIMEOUT_SECONDS", "60")),
        require_active_stations=os.getenv('IONOSCOPE_REQUIRE_ACTIVE_STATIONS', 'false').lower() == 'true',
        space_weather_enabled=os.getenv('IONOSCOPE_SPACE_WEATHER_ENABLED', 'true').lower() == 'true',
        p533_binary=os.getenv('IONOSCOPE_P533_BINARY', Settings.p533_binary),
        p533_data_dir=os.getenv('IONOSCOPE_P533_DATA_DIR', Settings.p533_data_dir),
        data_api_url=os.getenv("IONOSCOPE_DATA_API_URL", Settings.data_api_url).rstrip("/"),
        ml_service_url=os.getenv("IONOSCOPE_ML_SERVICE_URL", Settings.ml_service_url).rstrip("/"),
        request_timeout_seconds=float(
            os.getenv("IONOSCOPE_REQUEST_TIMEOUT_SECONDS", str(Settings.request_timeout_seconds))
        ),
        forecast_cache_dir=Path(os.getenv("IONOSCOPE_FORECAST_CACHE_DIR", str(Settings.forecast_cache_dir))),
        forecast_stale_after_minutes=float(
            os.getenv("IONOSCOPE_FORECAST_STALE_AFTER_MINUTES", str(Settings.forecast_stale_after_minutes))
        ),
        forecast_expire_after_minutes=float(
            os.getenv("IONOSCOPE_FORECAST_EXPIRE_AFTER_MINUTES", str(Settings.forecast_expire_after_minutes))
        ),
    )
