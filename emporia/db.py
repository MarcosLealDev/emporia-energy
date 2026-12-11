"""PostgreSQL / TimescaleDB schema and write helpers.

Everything lives in the `emporia` schema. Usage is stored as kWh per bucket,
exactly as Emporia reports it, in one hypertable per scale.
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Iterable, Optional, Sequence, Tuple

from psycopg_pool import ConnectionPool

from .config import Settings

log = logging.getLogger(__name__)

# table -> (chunk interval, compress after) ; retention handled separately
USAGE_TABLES = {
    "usage_1s": ("1 day", "1 day"),
    "usage_1min": ("7 days", "8 days"),
    "usage_1h": ("30 days", "45 days"),
    "usage_1d": ("365 days", None),
}

BASE_SQL = """
CREATE EXTENSION IF NOT EXISTS timescaledb;
CREATE SCHEMA IF NOT EXISTS emporia;

CREATE TABLE IF NOT EXISTS emporia.devices (
    device_gid    BIGINT PRIMARY KEY,
    name          TEXT,
    model         TEXT,
    firmware      TEXT,
    time_zone     TEXT,
    cent_per_kwh  DOUBLE PRECISION,
    parent_gid    BIGINT,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS emporia.channels (
    device_gid        BIGINT NOT NULL,
    channel_num       TEXT   NOT NULL,
    name              TEXT,
    multiplier        DOUBLE PRECISION,
    channel_type_gid  INT,
    is_mains          BOOLEAN NOT NULL DEFAULT false,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (device_gid, channel_num)
);

-- "filled through" watermarks for each collection tier
CREATE TABLE IF NOT EXISTS emporia.state (
    key    TEXT PRIMARY KEY,
    value  TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS emporia.electric_live (
    ts           TIMESTAMPTZ NOT NULL,
    device_gid   BIGINT NOT NULL,
    channel_num  TEXT   NOT NULL,
    volts        DOUBLE PRECISION,
    amps         DOUBLE PRECISION,
    PRIMARY KEY (device_gid, channel_num, ts)
);
"""

USAGE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS emporia.{t} (
    ts           TIMESTAMPTZ NOT NULL,
    device_gid   BIGINT NOT NULL,
    channel_num  TEXT   NOT NULL,
    kwh          DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (device_gid, channel_num, ts)
);
"""

CAGG_SQL = """
CREATE MATERIALIZED VIEW IF NOT EXISTS emporia.usage_15min
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT time_bucket('15 minutes', ts) AS ts, device_gid, channel_num, sum(kwh) AS kwh
FROM emporia.usage_1min
GROUP BY 1, 2, 3
WITH NO DATA;
"""


def make_pool(cfg: Settings, max_size: int) -> ConnectionPool:
    # keep this small: the PostgreSQL role may have a low CONNECTION LIMIT
    pool = ConnectionPool(cfg.conninfo, min_size=1, max_size=max(1, max_size), open=False,
                          kwargs={"autocommit": True}, max_idle=300, timeout=60)
    pool.open(wait=True, timeout=30)
    return pool


def migrate(pool: ConnectionPool, cfg: Settings) -> None:
    with pool.connection() as c:
        has = c.execute(
            "SELECT 1 FROM pg_available_extensions WHERE name='timescaledb'").fetchone()
        if not has:
            raise RuntimeError("TimescaleDB extension is not available on this PostgreSQL server")
        c.execute(BASE_SQL)
        c.execute("""SELECT create_hypertable('emporia.electric_live', by_range('ts', INTERVAL '1 day'),
                     if_not_exists => TRUE)""")
        for t, (chunk, _) in USAGE_TABLES.items():
            c.execute(USAGE_TABLE_SQL.format(t=t))
            c.execute(f"SELECT create_hypertable('emporia.{t}', by_range('ts', INTERVAL '{chunk}'), "
                      "if_not_exists => TRUE)")

        compressed = {r[0] for r in c.execute(
            "SELECT DISTINCT hypertable_name FROM timescaledb_information.compression_settings "
            "WHERE hypertable_schema='emporia'").fetchall()}
        for t, (_, after) in list(USAGE_TABLES.items()) + [("electric_live", ("", "1 day"))]:
            if after is None:
                continue
            if t not in compressed:
                c.execute(f"ALTER TABLE emporia.{t} SET (timescaledb.compress, "
                          "timescaledb.compress_segmentby = 'device_gid, channel_num', "
                          "timescaledb.compress_orderby = 'ts')")
            # replace the policy when the interval changed (if_not_exists alone would keep the old one)
            cur = c.execute("SELECT config->>'compress_after' FROM timescaledb_information.jobs "
                            "WHERE proc_name='policy_compression' AND hypertable_schema='emporia' "
                            "AND hypertable_name=%s", (t,)).fetchone()
            if cur and cur[0] != after:
                c.execute(f"SELECT remove_compression_policy('emporia.{t}', if_exists => TRUE)")
            c.execute(f"SELECT add_compression_policy('emporia.{t}', INTERVAL '{after}', if_not_exists => TRUE)")

        # retention for the high-volume tables (0 = keep forever)
        for t in ("usage_1s", "electric_live"):
            c.execute(f"SELECT remove_retention_policy('emporia.{t}', if_exists => TRUE)")
            if cfg.retention_1s_days > 0:
                c.execute(f"SELECT add_retention_policy('emporia.{t}', INTERVAL '{int(cfg.retention_1s_days)} days')")

        c.execute(CAGG_SQL)
        c.execute("""SELECT add_continuous_aggregate_policy('emporia.usage_15min',
                       start_offset => INTERVAL '9 days', end_offset => INTERVAL '15 minutes',
                       schedule_interval => INTERVAL '15 minutes', if_not_exists => TRUE)""")
    log.info("schema ready")


Row = Tuple[dt.datetime, int, str, float]


def upsert_usage(pool: ConnectionPool, table: str, rows: Sequence[Row]) -> int:
    """Bulk upsert (ts, device_gid, channel_num, kwh) rows via COPY + INSERT ... ON CONFLICT."""
    if not rows:
        return 0
    assert table in USAGE_TABLES
    with pool.connection() as c:
        with c.transaction():
            c.execute("CREATE TEMP TABLE IF NOT EXISTS _stage (ts timestamptz, device_gid bigint, "
                      "channel_num text, kwh double precision) ON COMMIT DELETE ROWS")
            with c.cursor().copy("COPY _stage (ts, device_gid, channel_num, kwh) FROM STDIN") as cp:
                for r in rows:
                    cp.write_row(r)
            c.execute(f"""INSERT INTO emporia.{table} (ts, device_gid, channel_num, kwh)
                          SELECT DISTINCT ON (device_gid, channel_num, ts) ts, device_gid, channel_num, kwh
                          FROM _stage
                          ON CONFLICT (device_gid, channel_num, ts) DO UPDATE SET kwh = EXCLUDED.kwh""")
    return len(rows)


def insert_electric(pool: ConnectionPool, rows: Iterable[Tuple[dt.datetime, int, str, Optional[float], Optional[float]]]) -> None:
    rows = list(rows)
    if not rows:
        return
    with pool.connection() as c:
        with c.cursor() as cur:
            cur.executemany("""INSERT INTO emporia.electric_live (ts, device_gid, channel_num, volts, amps)
                               VALUES (%s, %s, %s, %s, %s)
                               ON CONFLICT (device_gid, channel_num, ts)
                               DO UPDATE SET volts = EXCLUDED.volts, amps = EXCLUDED.amps""", rows)


def get_state(pool: ConnectionPool, key: str) -> Optional[dt.datetime]:
    with pool.connection() as c:
        r = c.execute("SELECT value FROM emporia.state WHERE key = %s", (key,)).fetchone()
        return r[0] if r else None


def set_state(pool: ConnectionPool, key: str, value: dt.datetime) -> None:
    with pool.connection() as c:
        c.execute("""INSERT INTO emporia.state (key, value) VALUES (%s, %s)
                     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (key, value))
