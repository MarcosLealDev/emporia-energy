"""Settings loaded from environment variables (and .env when present)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from dotenv import load_dotenv

load_dotenv()


def _int(name: str, default: int) -> int:
    v = os.environ.get(name, "").strip()
    return int(v) if v else default


def _float(name: str, default: Optional[float]) -> Optional[float]:
    v = os.environ.get(name, "").strip()
    return float(v) if v else default


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name, "").strip().lower()
    return default if not v else v in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    emporia_username: str
    emporia_password: str
    pg_host: str
    pg_port: int
    pg_db: str
    pg_user: str
    pg_password: str
    data_dir: str
    timezone: Optional[str]
    live_poll_seconds: float
    electric_poll_seconds: float
    second_history_enabled: bool
    retention_1s_days: int
    max_history_days: int
    request_delay: float
    electricity_rate: Optional[float]
    week_start: int  # 0=Monday ... 6=Sunday
    web_user: Optional[str]
    web_password: Optional[str]

    @property
    def conninfo(self) -> str:
        from psycopg.conninfo import make_conninfo

        return make_conninfo(
            host=self.pg_host,
            port=self.pg_port,
            dbname=self.pg_db,
            user=self.pg_user,
            password=self.pg_password,
            application_name="emporia-energy",
        )

    @property
    def token_file(self) -> str:
        return os.path.join(self.data_dir, "keys.json")


def load() -> Settings:
    return Settings(
        emporia_username=os.environ.get("EMPORIA_USERNAME", ""),
        emporia_password=os.environ.get("EMPORIA_PASSWORD", ""),
        pg_host=os.environ.get("POSTGRES_HOST", "localhost"),
        pg_port=_int("POSTGRES_PORT", 5432),
        pg_db=os.environ.get("POSTGRES_DB", "postgres"),
        pg_user=os.environ.get("POSTGRES_USER", "postgres"),
        pg_password=os.environ.get("POSTGRES_PASSWORD", ""),
        data_dir=os.environ.get("DATA_DIR", "./data"),
        timezone=os.environ.get("TZ") or None,
        live_poll_seconds=max(1.0, _float("LIVE_POLL_SECONDS", 2.0)),
        electric_poll_seconds=max(1.0, _float("ELECTRIC_POLL_SECONDS", 10.0)),
        second_history_enabled=_bool("SECOND_HISTORY_ENABLED", True),
        retention_1s_days=_int("RETENTION_1S_DAYS", 90),
        max_history_days=_int("MAX_HISTORY_DAYS", 730),
        request_delay=_float("REQUEST_DELAY_SECONDS", 0.2),
        electricity_rate=_float("ELECTRICITY_RATE", None),
        week_start=_int("WEEK_START", 6),
        web_user=os.environ.get("WEB_USER") or None,
        web_password=os.environ.get("WEB_PASSWORD") or None,
    )
