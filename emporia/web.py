"""Read-only dashboard over the TimescaleDB data written by the collector."""
from __future__ import annotations

import base64
import csv
import datetime as dt
import io
import os
import secrets
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import config, db

UTC = dt.timezone.utc
HERE = os.path.dirname(__file__)
cfg = config.load()
pool = db.make_pool(cfg, int(os.environ.get("WEB_DB_CONNECTIONS", "1")))

app = FastAPI(title="Emporia Energy", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")

RANGES = ("live", "min", "hr", "day", "wk", "mo", "yr")
Key = Tuple[int, str]


# ---------------------------------------------------------------- auth
@app.middleware("http")
async def basic_auth(request: Request, call_next):
    if cfg.web_user and cfg.web_password and request.url.path != "/healthz":
        ok = False
        hdr = request.headers.get("authorization", "")
        if hdr.lower().startswith("basic "):
            try:
                user, _, pw = base64.b64decode(hdr[6:]).decode().partition(":")
                ok = secrets.compare_digest(user, cfg.web_user) and secrets.compare_digest(pw, cfg.web_password)
            except Exception:  # noqa: BLE001
                ok = False
        if not ok:
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Emporia"'})
    return await call_next(request)


# ------------------------------------------------------------- helpers
def q(sql: str, params=()) -> list:
    with pool.connection() as c:
        return c.execute(sql, params).fetchall()


_meta_cache: Tuple[float, Optional[dict]] = (0.0, None)


def meta() -> dict:
    global _meta_cache
    import time
    if _meta_cache[1] is not None and time.monotonic() - _meta_cache[0] < 60:
        return _meta_cache[1]
    _meta_cache = (time.monotonic(), _meta())
    return _meta_cache[1]


def _meta() -> dict:
    devices = q("SELECT device_gid, name, model, time_zone, cent_per_kwh, parent_gid FROM emporia.devices ORDER BY device_gid")
    channels = q("SELECT device_gid, channel_num, name, multiplier, channel_type_gid, is_mains "
                 "FROM emporia.channels ORDER BY device_gid, is_mains DESC, "
                 "CASE WHEN channel_num ~ '^[0-9]+$' THEN channel_num::int ELSE 0 END")
    tzname = cfg.timezone or next((d[3] for d in devices if d[3]), "UTC")
    rate = cfg.electricity_rate
    if rate is None:
        rate = next(((d[4] or 0) / 100.0 for d in devices if d[4]), 0.0)
    return {
        "timezone": tzname,
        "rate": rate,
        "devices": [dict(gid=d[0], name=d[1], model=d[2]) for d in devices],
        "channels": [dict(gid=c[0], num=c[1], name=c[2], mains=c[5], type=c[4]) for c in channels],
        "oldest_1s": (lambda r: r[0][0].isoformat() if r and r[0][0] else None)(
            q("SELECT min(ts) FROM emporia.usage_1s")),
    }


LIVE_WINDOW = dt.timedelta(minutes=10)


def live_window(offset: int, now: Optional[dt.datetime] = None) -> Tuple[dt.datetime, dt.datetime]:
    """Live view: offset 0 = the rolling last 10 minutes; offset n = the n-th aligned
    10-minute window before that (browsable back as far as 1-second data is kept)."""
    now = now or dt.datetime.now(UTC)
    if offset <= 0:
        return now - LIVE_WINDOW, now
    w = int(LIVE_WINDOW.total_seconds())
    e = dt.datetime.fromtimestamp(int(now.timestamp()) // w * w, UTC) - (offset - 1) * LIVE_WINDOW
    return e - LIVE_WINDOW, e


def tz() -> ZoneInfo:
    return ZoneInfo(meta()["timezone"])


def period(rng: str, offset: int, now: Optional[dt.datetime] = None) -> Tuple[dt.datetime, dt.datetime]:
    """Start/end (UTC) of the current period for a range, `offset` periods back."""
    z = tz()
    now = (now or dt.datetime.now(UTC)).astimezone(z)
    if rng == "min":
        s, step = now.replace(second=0, microsecond=0), relativedelta(minutes=1)
    elif rng == "hr":
        s, step = now.replace(minute=0, second=0, microsecond=0), relativedelta(hours=1)
    elif rng == "day":
        s, step = now.replace(hour=0, minute=0, second=0, microsecond=0), relativedelta(days=1)
    elif rng == "wk":
        d = now.replace(hour=0, minute=0, second=0, microsecond=0)
        s, step = d - dt.timedelta(days=(d.weekday() - cfg.week_start) % 7), relativedelta(weeks=1)
    elif rng == "mo":
        s, step = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0), relativedelta(months=1)
    elif rng == "yr":
        s, step = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0), relativedelta(years=1)
    else:
        raise HTTPException(400, f"bad range {rng}")
    if rng in ("min", "hr"):  # fixed-length: do arithmetic in UTC
        su = s.astimezone(UTC) - offset * (dt.timedelta(minutes=1) if rng == "min" else dt.timedelta(hours=1))
        return su, su + (dt.timedelta(minutes=1) if rng == "min" else dt.timedelta(hours=1))
    s = s - step * offset  # wall-clock arithmetic (DST safe)
    e = s + step
    s = s.replace(tzinfo=None).replace(tzinfo=z)
    e = e.replace(tzinfo=None).replace(tzinfo=z)
    return s.astimezone(UTC), e.astimezone(UTC)


def watermarks() -> Dict[str, dt.datetime]:
    return {k: v for k, v in q("SELECT key, value FROM emporia.state")}


def _floor(t: dt.datetime, kind: str, z: ZoneInfo) -> dt.datetime:
    if kind == "1D":
        lt = t.astimezone(z)
        return lt.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    sec = {"1H": 3600, "1MIN": 60, "1S": 1}[kind]
    return dt.datetime.fromtimestamp(int(t.timestamp()) // sec * sec, UTC)


def energy(s: dt.datetime, e: dt.datetime) -> Dict[Key, float]:
    """kWh per channel in [s, e), stitching the coarsest complete data with finer data,
    and estimating the not-yet-backfilled tail from live 1-second samples."""
    z = tz()
    wm = watermarks()
    now = dt.datetime.now(UTC)
    e_eff = min(e, now)
    cursor = s
    slices: List[Tuple[str, dt.datetime, dt.datetime]] = []
    for kind, table in (("1D", "usage_1d"), ("1H", "usage_1h"), ("1MIN", "usage_1min"), ("1S", "usage_1s")):
        w = wm.get(f"fill_{kind}")
        if w is None or _floor(cursor, kind, z) != cursor:
            continue
        lim = _floor(min(e_eff, w), kind, z)
        if lim > cursor:
            slices.append((table, cursor, lim))
            cursor = lim
    out: Dict[Key, float] = {}
    if slices:
        sql = " UNION ALL ".join(
            f"SELECT device_gid, channel_num, kwh FROM emporia.{t} WHERE ts >= %s AND ts < %s" for t, _, _ in slices)
        params = [p for _, a, b in slices for p in (a, b)]
        for gid, ch, kwh in q(f"SELECT device_gid, channel_num, sum(kwh) FROM ({sql}) x GROUP BY 1, 2", params):
            out[(gid, ch)] = kwh or 0.0
    if cursor < e_eff:  # tail: average 1-second power x duration
        secs = (e_eff - cursor).total_seconds()
        for gid, ch, avg in q("SELECT device_gid, channel_num, avg(kwh) FROM emporia.usage_1s "
                              "WHERE ts >= %s AND ts < %s GROUP BY 1, 2", (cursor, e_eff)):
            out[(gid, ch)] = out.get((gid, ch), 0.0) + (avg or 0.0) * secs
    return out


def window_avg(unit: str, s: dt.datetime, e: dt.datetime) -> Tuple[Dict[Key, float], Optional[dt.datetime], Dict[str, float]]:
    """Average kW / volts / amps per channel over a past live window."""
    extra: Dict[str, float] = {}
    if unit in ("volts", "amps"):
        rows = q(f"""SELECT device_gid, channel_num, avg({unit}), max(ts) FROM emporia.electric_live
                     WHERE ts >= %s AND ts < %s GROUP BY 1, 2""", (s, e))
        vals = {}
        for gid, ch, v, _ in rows:
            if ch.startswith("Mains_"):
                extra[ch.replace("Mains_", "L")] = v
            elif v is not None:
                vals[(gid, ch)] = v
        return vals, max((r[3] for r in rows), default=None), extra
    rows = q("""SELECT device_gid, channel_num, avg(kwh), max(ts) FROM emporia.usage_1s
                WHERE ts >= %s AND ts < %s GROUP BY 1, 2""", (s, e))
    return {(r[0], r[1]): (r[2] or 0.0) * 3600.0 for r in rows}, max((r[3] for r in rows), default=None), extra


def live_values(unit: str) -> Tuple[Dict[Key, float], Optional[dt.datetime], Dict[str, float]]:
    """Latest per-channel value: kW from usage_1s, or volts/amps from electric_live."""
    extra: Dict[str, float] = {}
    if unit in ("volts", "amps"):
        col = "volts" if unit == "volts" else "amps"
        rows = q(f"""SELECT DISTINCT ON (device_gid, channel_num) device_gid, channel_num, {col}, ts
                     FROM emporia.electric_live WHERE ts > now() - interval '2 minutes'
                     ORDER BY device_gid, channel_num, ts DESC""")
        vals = {}
        for gid, ch, v, _ in rows:
            if ch.startswith("Mains_"):
                extra[ch.replace("Mains_", "L")] = v
            elif v is not None:
                vals[(gid, ch)] = v
        latest = max((r[3] for r in rows), default=None)
        return vals, latest, extra
    rows = q("""SELECT DISTINCT ON (device_gid, channel_num) device_gid, channel_num, kwh, ts
                FROM emporia.usage_1s WHERE ts > now() - interval '1 minute'
                ORDER BY device_gid, channel_num, ts DESC""")
    return {(r[0], r[1]): r[2] * 3600.0 for r in rows}, max((r[3] for r in rows), default=None), extra


def build_table(rng: str, unit: str, offset: int) -> dict:
    m = meta()
    names = {(c["gid"], c["num"]): c for c in m["channels"]}
    if rng == "live":
        unit = unit if unit in ("kw", "amps", "volts") else "kw"
        if offset > 0:
            s, e = live_window(offset)
            vals, latest, extra = window_avg(unit, s, e)
        else:
            vals, latest, extra = live_values(unit)
            s = e = latest
    else:
        unit = unit if unit in ("kwh", "cost") else "kwh"
        s, e = period(rng, offset)
        vals, extra = energy(s, e), {}
        latest = None
        if unit == "cost":
            vals = {k: v * m["rate"] for k, v in vals.items()}

    mains_keys = [k for k, c in names.items() if c["mains"]]
    mains_gids = {k[0] for k in mains_keys}
    total = sum(vals.get(k, 0.0) for k in mains_keys) if unit != "volts" else None
    rows, circuit_sum = [], 0.0
    for k, c in names.items():
        if c["mains"]:
            continue
        v = vals.get(k)
        if v is None:
            v = 0.0
        if k[0] in mains_gids:
            circuit_sum += v
        rows.append(dict(gid=k[0], num=k[1], name=c["name"], type=c["type"], value=v,
                         pct=(v / total * 100) if total and unit not in ("volts", "amps") else None))
    rows.sort(key=lambda r: r["value"], reverse=True)
    unmonitored = None
    if total is not None and unit not in ("amps",):
        unmonitored = max(total - circuit_sum, 0.0)
    return dict(range=rng, unit=unit, offset=offset,
                start=s.isoformat() if s else None, end=e.isoformat() if e else None,
                updated=latest.isoformat() if latest else None,
                total=total, mains=[dict(gid=k[0], num=k[1]) for k in mains_keys],
                extra=extra, rows=rows,
                unmonitored=dict(value=unmonitored, pct=(unmonitored / total * 100) if total and unmonitored is not None else None),
                rate=m["rate"], timezone=m["timezone"],
                has_older=(rng != "live" or (m["oldest_1s"] is not None and s is not None
                           and live_window(offset + 1)[1] > dt.datetime.fromisoformat(m["oldest_1s"]))))


# series config: range -> list of (table, bucket, table step seconds) in preference order
SERIES = {
    "live": [("usage_1s", "1 second", 1)],
    "min": [("usage_1s", "1 second", 1), ("usage_1min", "1 minute", 60)],
    "hr": [("usage_1s", "1 minute", 1), ("usage_1min", "1 minute", 60)],
    "day": [("usage_15min", "15 minutes", 900), ("usage_1h", "1 hour", 3600)],
    "wk": [("usage_1h", "1 hour", 3600)],
    "mo": [("usage_1d", "1 day", 86400)],
    "yr": [("usage_1d", "1 month", 86400)],
}


def series(rng: str, unit: str, offset: int, channels: List[Key]) -> dict:
    m = meta()
    if rng == "live":
        s, e = live_window(offset)
    else:
        s, e = period(rng, offset)
    if unit in ("volts", "amps") and rng in ("live", "min"):
        col = unit
        rows = q(f"""SELECT ts, device_gid, channel_num, {col} FROM emporia.electric_live
                     WHERE ts >= %s AND ts < %s ORDER BY ts""", (s, e))
        want = set(channels)
        out: Dict[str, list] = {}
        for ts, gid, ch, v in rows:
            if (gid, ch) in want or (ch.startswith("Mains_") and any(c[0] == gid and names_is_mains(m, c) for c in want)):
                out.setdefault(f"{gid}:{ch}", []).append([ts.isoformat(), v])
        return dict(unit=unit, start=s.isoformat(), end=e.isoformat(), series=out)

    gids = [c[0] for c in channels]
    nums = [c[1] for c in channels]
    for table, bucket, step in SERIES[rng]:
        tzname = m["timezone"]
        bucket_expr = (f"time_bucket(INTERVAL '{bucket}', ts, '{tzname}')" if bucket in ("1 day", "1 month")
                       else f"time_bucket(INTERVAL '{bucket}', ts)")
        rows = q(f"""SELECT {bucket_expr} AS b, device_gid, channel_num, sum(kwh), avg(kwh), count(*)
                     FROM emporia.{table}
                     WHERE ts >= %s AND ts < %s
                       AND (device_gid, channel_num) IN (SELECT * FROM unnest(%s::bigint[], %s::text[]))
                     GROUP BY 1, 2, 3 ORDER BY 1""", (s, e, gids, nums))
        if rows:
            break
    out = {}
    bucket_secs = {"1 second": 1, "1 minute": 60, "15 minutes": 900, "1 hour": 3600, "1 day": 86400}.get(bucket)
    for b, gid, ch, ssum, savg, n in rows:
        if unit == "kw":
            v = savg * 3600.0 / step  # average kW over bucket
        else:
            # kWh in bucket; sparse 1-second data (live samples) is scaled up by its average
            v = savg * bucket_secs if (table == "usage_1s" and bucket_secs) else ssum
            if unit == "cost":
                v *= m["rate"]
        out.setdefault(f"{gid}:{ch}", []).append([b.isoformat(), v])
    return dict(unit=unit, start=s.isoformat(), end=e.isoformat(), bucket=bucket, series=out)


def names_is_mains(m: dict, key: Key) -> bool:
    return any(c["gid"] == key[0] and c["num"] == key[1] and c["mains"] for c in m["channels"])


def parse_channels(spec: str, m: dict) -> List[Key]:
    if spec in ("", "total"):
        return [(c["gid"], c["num"]) for c in m["channels"] if c["mains"]]
    if spec == "all":
        return [(c["gid"], c["num"]) for c in m["channels"] if not c["mains"]]
    out = []
    for part in spec.split(";"):
        gid, _, num = part.partition(":")
        out.append((int(gid), num))
    return out


# -------------------------------------------------------------- routes
@app.get("/", response_class=HTMLResponse)
def index():
    with open(os.path.join(HERE, "templates", "index.html"), encoding="utf-8") as f:
        return f.read()


@app.get("/api/meta")
def api_meta():
    return meta()


@app.get("/api/table")
def api_table(range: str = Query("live"), unit: str = "kw", offset: int = 0):
    if range not in RANGES:
        raise HTTPException(400, "bad range")
    return build_table(range, unit, max(offset, 0))


@app.get("/api/series")
def api_series(range: str = Query("live"), unit: str = "kw", offset: int = 0, channels: str = "total"):
    if range not in RANGES:
        raise HTTPException(400, "bad range")
    return series(range, unit, max(offset, 0), parse_channels(channels, meta()))


@app.get("/api/export.csv")
def api_export(range: str = Query("day"), unit: str = "kwh", offset: int = 0, channels: str = "all"):
    if range not in RANGES:
        raise HTTPException(400, "bad range")
    m = meta()
    keys = parse_channels(channels, m)
    if channels == "all":
        keys = [(c["gid"], c["num"]) for c in m["channels"]]
    data = series(range, unit, max(offset, 0), keys)
    names = {f'{c["gid"]}:{c["num"]}': c["name"] for c in m["channels"]}
    z = ZoneInfo(m["timezone"])
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["timestamp_local", "device_gid", "channel", "name", data["unit"]])
    for key, pts in data["series"].items():
        gid, _, num = key.partition(":")
        for ts, v in pts:
            w.writerow([dt.datetime.fromisoformat(ts).astimezone(z).isoformat(), gid, num, names.get(key, num), v])
    fn = f"emporia_{range}_{offset}_{data['unit']}.csv"
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{fn}"'})


@app.get("/healthz")
def healthz():
    try:
        r = q("SELECT max(ts) FROM emporia.usage_1s WHERE ts > now() - interval '1 hour'")
        last = r[0][0]
        age = (dt.datetime.now(UTC) - last).total_seconds() if last else None
        ok = age is not None and age < 120
        return JSONResponse({"db": "ok", "last_live_sample_age_s": age, "collector": "ok" if ok else "stale"},
                            status_code=200 if ok else 503)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"db": "error", "error": str(e)}, status_code=503)
