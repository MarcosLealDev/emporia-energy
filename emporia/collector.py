"""Emporia -> TimescaleDB collector.

Tiers (measured against the live Emporia API, Dec 2026):
  scale  kept by Emporia   max window per getChartUsage call
  1S     ~7 days           1 hour
  1MIN   ~7 days           12 hours
  1H     since install     30 days
  1D     since install     365 days

* live thread   : v1 device-list usage (SECOND) every LIVE_POLL_SECONDS -> usage_1s,
                  plus VOLTS / AMP_HOURS every ELECTRIC_POLL_SECONDS -> electric_live
* history thread: per-channel getChartUsage back-fill / gap-fill for 1S, 1MIN, 1H, 1D
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import logging.handlers
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests
from pyemvue import PyEmVue
from pyemvue.device import VueDeviceChannel

from . import config, db

log = logging.getLogger("emporia.collector")
UTC = dt.timezone.utc
MAINS = "1,2,3"
LIVE_SHIFT = dt.timedelta(seconds=2)
SKIP_CHANNELS = {"Balance", "MainsFromGrid", "MainsToGrid"}


COOLDOWN_FIRST = 60.0   # first pause after an HTTP 429, doubled on each further 429
COOLDOWN_MAX = 300.0


class RateLimited(Exception):
    """Emporia answered 429 recently; calls are paused for `wait` more seconds (nothing was sent)."""

    def __init__(self, wait: float):
        super().__init__(f"Emporia rate limit (HTTP 429); API calls paused for another {wait:.0f}s")
        self.wait = wait


def utcnow() -> dt.datetime:
    return dt.datetime.now(UTC)


@dataclass
class Tier:
    name: str            # Emporia scale string
    table: str
    step: dt.timedelta   # bucket width (1D handled in local time)
    chunk: dt.timedelta  # max window per API call
    every: float         # seconds between fills
    overlap: dt.timedelta  # re-fetch this much before the watermark (late / revised data)
    history: dt.timedelta  # how far back Emporia keeps it / we want it
    settle: dt.timedelta   # don't ask for data newer than now - settle


class Collector:
    def __init__(self, cfg: config.Settings):
        self.cfg = cfg
        self.pool = db.make_pool(cfg, int(os.environ.get("COLLECTOR_DB_CONNECTIONS", "2")))
        self.vue = PyEmVue()
        self.api_lock = threading.Lock()
        self.stop = threading.Event()
        # rate-limit cool-down and call counters (all guarded by api_lock)
        self.blocked_until = 0.0
        self.cooldown = 0.0
        self.blocked_since: Optional[float] = None
        self.skipped = 0
        self.calls_hour = 0
        self.calls_day = 0
        self.limited_hour = 0
        self.stats_hour = utcnow().replace(minute=0, second=0, microsecond=0)
        self.channels: List[VueDeviceChannel] = []
        self.gids: List[int] = []
        self.tz = ZoneInfo(cfg.timezone) if cfg.timezone else UTC
        hist = dt.timedelta(days=cfg.max_history_days)
        self.tiers = [
            Tier("1D", "usage_1d", dt.timedelta(days=1), dt.timedelta(days=360), 3600,
                 dt.timedelta(days=3), hist, dt.timedelta(minutes=5)),
            Tier("1H", "usage_1h", dt.timedelta(hours=1), dt.timedelta(days=30), 3600,
                 dt.timedelta(days=2), hist, dt.timedelta(minutes=5)),
            Tier("1MIN", "usage_1min", dt.timedelta(minutes=1), dt.timedelta(hours=12), 1800,
                 dt.timedelta(minutes=20), dt.timedelta(days=7), dt.timedelta(seconds=30)),
        ]
        if cfg.second_history_enabled:
            self.tiers.append(
                Tier("1S", "usage_1s", dt.timedelta(seconds=1), dt.timedelta(hours=1), 900,
                     dt.timedelta(minutes=5), dt.timedelta(days=7), dt.timedelta(seconds=30)))

    # ------------------------------------------------------------------ API
    def login(self) -> None:
        os.makedirs(self.cfg.data_dir, exist_ok=True)
        with self.api_lock:
            self.vue.login(username=self.cfg.emporia_username, password=self.cfg.emporia_password,
                           token_storage_file=self.cfg.token_file)
        log.info("logged in to Emporia")

    def api(self, fn: Callable, *args, **kwargs):
        """Serialize API calls, re-login once on 401, and pause every call after an HTTP 429.

        While paused, nothing is sent to Emporia and RateLimited is raised instead, so one 429
        cannot turn into hundreds of wasted calls (one per channel, one per live poll)."""
        for attempt in (1, 2):
            try:
                with self.api_lock:
                    wait = self.blocked_until - time.monotonic()
                    if wait > 0:
                        self.skipped += 1
                        raise RateLimited(wait)
                    self.calls_hour += 1
                    self.calls_day += 1
                    try:
                        result = fn(*args, **kwargs)
                    except requests.HTTPError as e:
                        if e.response is not None and e.response.status_code == 429:
                            self._start_cooldown(e.response)
                        raise
                    self._end_cooldown()
                    return result
            except requests.HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                if status == 401 and attempt == 1:
                    log.warning("401 from Emporia, logging in again")
                    self.login()
                    continue
                raise

    def _start_cooldown(self, resp: requests.Response) -> None:
        """Called with api_lock held after a 429."""
        self.limited_hour += 1
        try:
            hinted = float(resp.headers.get("Retry-After", ""))
        except ValueError:
            hinted = 0.0
        self.cooldown = min(max(hinted, self.cooldown * 2, COOLDOWN_FIRST), COOLDOWN_MAX)
        self.blocked_until = time.monotonic() + self.cooldown
        if self.blocked_since is None:
            self.blocked_since = time.monotonic()
            self.skipped = 0
            log.warning("Emporia returned HTTP 429 (too many requests) after %d API calls today (UTC); "
                        "pausing all API calls and retrying in %.0fs", self.calls_day, self.cooldown)

    def _end_cooldown(self) -> None:
        """Called with api_lock held after a successful call."""
        if self.blocked_since is not None:
            log.info("Emporia accepted requests again after %.0f min (%d calls held back)",
                     (time.monotonic() - self.blocked_since) / 60, self.skipped)
        self.blocked_since = None
        self.cooldown = 0.0

    def log_call_stats(self) -> None:
        """Once per UTC hour: how many API calls were made, and how many got a 429."""
        now = utcnow()
        hour = now.replace(minute=0, second=0, microsecond=0)
        with self.api_lock:
            if hour == self.stats_hour:
                return
            if hour.date() != self.stats_hour.date():
                self.calls_day = 0
            log.info("API calls %s UTC: %d (429 responses: %d); %d so far on %s UTC",
                     self.stats_hour.strftime("%H:00"), self.calls_hour, self.limited_hour,
                     self.calls_day, hour.date())
            self.calls_hour = self.limited_hour = 0
            self.stats_hour = hour

    # ------------------------------------------------------------ discovery
    def discover(self) -> None:
        devices = self.api(self.vue.get_devices)
        merged: Dict[int, dict] = {}
        for d in devices:
            m = merged.setdefault(d.device_gid, {"dev": d, "name": "", "model": "", "fw": "",
                                                 "parent": None, "channels": {}})
            m["name"] = m["name"] or d.device_name or d.display_name
            m["model"] = m["model"] or d.model
            m["fw"] = m["fw"] or d.firmware
            parent = getattr(d, "parent_device_gid", None)
            if parent:
                m["parent"] = parent
            for ch in d.channels:
                m["channels"].setdefault(ch.channel_num, ch)

        with self.pool.connection() as c:
            for gid, m in merged.items():
                props = self.api(self.vue.populate_device_properties, m["dev"])
                if not self.cfg.timezone and props.time_zone and self.tz is UTC:
                    self.tz = ZoneInfo(props.time_zone)
                c.execute("""INSERT INTO emporia.devices (device_gid, name, model, firmware, time_zone,
                                 cent_per_kwh, parent_gid, updated_at)
                             VALUES (%s,%s,%s,%s,%s,%s,%s, now())
                             ON CONFLICT (device_gid) DO UPDATE SET name=EXCLUDED.name, model=EXCLUDED.model,
                               firmware=EXCLUDED.firmware, time_zone=EXCLUDED.time_zone,
                               cent_per_kwh=EXCLUDED.cent_per_kwh, parent_gid=EXCLUDED.parent_gid,
                               updated_at=now()""",
                          (gid, m["name"] or props.device_name, m["model"], m["fw"], props.time_zone,
                           props.usage_cent_per_kw_hour, m["parent"]))
                for num, ch in m["channels"].items():
                    c.execute("""INSERT INTO emporia.channels (device_gid, channel_num, name, multiplier,
                                     channel_type_gid, is_mains, updated_at)
                                 VALUES (%s,%s,%s,%s,%s,%s, now())
                                 ON CONFLICT (device_gid, channel_num) DO UPDATE SET name=EXCLUDED.name,
                                   multiplier=EXCLUDED.multiplier, channel_type_gid=EXCLUDED.channel_type_gid,
                                   is_mains=EXCLUDED.is_mains, updated_at=now()""",
                              (gid, num, ch.name or ("Main" if num == MAINS else f"Channel {num}"),
                               ch.channel_multiplier, ch.channel_type_gid, num == MAINS))
        self.gids = sorted(merged)
        self.channels = [ch for m in merged.values() for n, ch in m["channels"].items()
                         if n not in SKIP_CHANNELS]
        log.info("discovered %d device(s), %d channel(s); timezone %s",
                 len(self.gids), len(self.channels), self.tz)

    # ----------------------------------------------------------------- live
    @staticmethod
    def _walk(usage_devices) -> List[Tuple[int, str, object]]:
        out = []
        for gid, ud in usage_devices.items():
            for num, ch in ud.channels.items():
                out.append((gid, num, ch))
                if ch.nested_devices:
                    out.extend(Collector._walk(ch.nested_devices))
        return out

    def poll_live(self) -> int:
        res = self.api(self.vue.get_device_list_usage_v1, self.gids, None, "SECOND", "KILOWATT_HOURS")
        rows = []
        for gid, num, ch in self._walk(res):
            if num in SKIP_CHANNELS or ch.usage is None:
                continue
            # the v1 "now" reading describes the second ~2 s before the response instant
            ts = (ch.timestamp or utcnow()).astimezone(UTC).replace(microsecond=0) - LIVE_SHIFT
            rows.append((ts, gid, num, float(ch.usage)))
        return db.upsert_usage(self.pool, "usage_1s", rows)

    def poll_electric(self) -> None:
        volts = self.api(self.vue.get_device_list_usage_v1, self.gids, None, "SECOND", "VOLTAGE")
        amph = self.api(self.vue.get_device_list_usage_v1, self.gids, None, "SECOND", "AMP_HOURS")
        vals: Dict[Tuple[int, str], list] = {}
        ts = utcnow().replace(microsecond=0)
        for gid, num, ch in self._walk(volts):
            if ch.usage is not None:
                vals.setdefault((gid, num), [None, None])[0] = float(ch.usage)
        for gid, num, ch in self._walk(amph):
            if ch.usage is not None:  # amp-hours over one second -> amps
                vals.setdefault((gid, num), [None, None])[1] = float(ch.usage) * 3600.0
        db.insert_electric(self.pool, ((ts, g, n, v[0], v[1]) for (g, n), v in vals.items()
                                       if n not in ("Balance",)))

    def live_loop(self) -> None:
        interval = self.cfg.live_poll_seconds
        next_electric = 0.0
        while not self.stop.is_set():
            t0 = time.monotonic()
            try:
                self.poll_live()
                if t0 >= next_electric:
                    self.poll_electric()
                    next_electric = t0 + self.cfg.electric_poll_seconds
                interval = self.cfg.live_poll_seconds
            except RateLimited as e:  # already logged when the 429 arrived
                interval = max(e.wait, self.cfg.live_poll_seconds)
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code == 429:
                    interval = max(self.cooldown, self.cfg.live_poll_seconds)  # api() logged it
                else:
                    interval = min(max(interval * 2, 5), 120)
                    log.warning("live poll failed (%s: %s); retrying in %.0fs", type(e).__name__, e, interval)
            except Exception as e:  # noqa: BLE001 - keep polling whatever happens
                interval = min(max(interval * 2, 5), 120)
                log.warning("live poll failed (%s: %s); retrying in %.0fs", type(e).__name__, e, interval)
            self.stop.wait(max(0.0, interval - (time.monotonic() - t0)))

    # -------------------------------------------------------------- history
    def _floor(self, t: dt.datetime, tier: Tier) -> dt.datetime:
        if tier.name == "1D":
            lt = t.astimezone(self.tz)
            return lt.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
        step = int(tier.step.total_seconds())
        return dt.datetime.fromtimestamp(int(t.timestamp()) // step * step, UTC)

    def _points(self, tier: Tier, first: dt.datetime, values: list, end: dt.datetime):
        if tier.name == "1D":  # step in local calendar days (DST-safe)
            base = first.astimezone(self.tz)
            for i, v in enumerate(values):
                t = (base + dt.timedelta(days=i)).astimezone(UTC)
                if t >= end:
                    break
                if v is not None:
                    yield t, v
        else:
            for i, v in enumerate(values):
                t = first + tier.step * i
                if t >= end:
                    break
                if v is not None:
                    yield t, v

    def fill(self, tier: Tier) -> None:
        now = utcnow()
        target = now - tier.settle
        wm = db.get_state(self.pool, f"fill_{tier.name}")
        oldest = now - tier.history
        start = oldest if wm is None else max(wm - tier.overlap, oldest)
        start = self._floor(start, tier)
        if wm is None:
            log.info("[%s] initial backfill from %s", tier.name, start.isoformat())
        while start < target and not self.stop.is_set():
            end = min(start + tier.chunk, target)
            rows = []
            for ch in self.channels:
                try:
                    values, first = self.api(self.vue.get_chart_usage, ch, start, end, tier.name, "KilowattHours")
                except requests.HTTPError as e:
                    code = e.response.status_code if e.response is not None else None
                    if code == 429 or (code or 0) >= 500:
                        # Emporia is limiting us or broken: stop here and leave the watermark alone,
                        # so this chunk is fetched again on the next pass instead of being skipped.
                        raise
                    log.warning("[%s] %s/%s %s..%s: %s", tier.name, ch.device_gid, ch.channel_num,
                                start, end, e)
                    values, first = [], start
                first = (first or start).astimezone(UTC)
                for t, v in self._points(tier, first, values, end):
                    rows.append((t, ch.device_gid, ch.channel_num, float(v)))
                if self.cfg.request_delay:
                    self.stop.wait(self.cfg.request_delay)
            n = db.upsert_usage(self.pool, tier.table, rows)
            db.set_state(self.pool, f"fill_{tier.name}", end)
            log.info("[%s] %s .. %s  %d rows", tier.name, start.isoformat(timespec="seconds"),
                     end.isoformat(timespec="seconds"), n)
            start = end

    def history_loop(self) -> None:
        due = {t.name: 0.0 for t in self.tiers}
        last_discovery = time.monotonic()
        while not self.stop.is_set():
            for tier in self.tiers:
                if self.stop.is_set():
                    break
                if time.monotonic() >= due[tier.name]:
                    try:
                        self.fill(tier)
                        due[tier.name] = time.monotonic() + tier.every
                    except RateLimited as e:
                        due[tier.name] = time.monotonic() + max(e.wait, 30)
                    except requests.HTTPError as e:
                        log.warning("[%s] fill stopped: %s; will retry from the same point", tier.name, e)
                        due[tier.name] = time.monotonic() + 120
                    except Exception as e:  # noqa: BLE001
                        log.exception("[%s] fill failed: %s", tier.name, e)
                        due[tier.name] = time.monotonic() + 120
            self.log_call_stats()
            if time.monotonic() - last_discovery > 3600:
                try:
                    self.discover()
                    last_discovery = time.monotonic()
                except RateLimited:
                    pass  # try again on the next loop
                except Exception as e:  # noqa: BLE001
                    log.warning("re-discovery failed: %s", e)
                    last_discovery = time.monotonic()
            self.stop.wait(10)

    # ------------------------------------------------------------------ run
    def run(self, once: bool = False) -> None:
        db.migrate(self.pool, self.cfg)
        self.login()
        self.discover()
        if once:
            log.info("live rows: %d", self.poll_live())
            self.poll_electric()
            for tier in self.tiers:
                self.fill(tier)
            return
        threads = [threading.Thread(target=self.live_loop, name="live", daemon=True),
                   threading.Thread(target=self.history_loop, name="history", daemon=True)]
        for t in threads:
            t.start()
        while not self.stop.is_set():
            self.stop.wait(1)
        for t in threads:
            t.join(timeout=10)


def setup_logging(cfg: config.Settings, verbose: bool) -> None:
    """Log to stdout (docker logs) and, unless LOG_FILE=off, to a rotating file in the data folder
    so the history survives container re-creation: <DATA_DIR>/logs/collector.log, 5 x 5 MB."""
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(threadName)s %(name)s: %(message)s")
    handlers: List[logging.Handler] = [logging.StreamHandler()]
    path = os.environ.get("LOG_FILE", "").strip() or os.path.join(cfg.data_dir, "logs", "collector.log")
    file_error = None
    if path.lower() not in ("off", "none", "false", "0"):
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            handlers.append(logging.handlers.RotatingFileHandler(path, maxBytes=5_000_000, backupCount=4))
        except OSError as e:
            file_error = e
    for h in handlers:
        h.setFormatter(fmt)
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, handlers=handlers)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    if file_error:
        log.warning("not writing a log file (%s); logging to stdout only", file_error)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Collect Emporia Vue data into TimescaleDB")
    p.add_argument("--once", action="store_true", help="one live poll + one pass of every history tier, then exit")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    cfg = config.load()
    setup_logging(cfg, args.verbose)
    if not cfg.emporia_username or not cfg.emporia_password:
        log.error("EMPORIA_USERNAME / EMPORIA_PASSWORD are not set")
        return 2
    col = Collector(cfg)
    signal.signal(signal.SIGTERM, lambda *_: col.stop.set())
    signal.signal(signal.SIGINT, lambda *_: col.stop.set())
    col.run(once=args.once)
    return 0


if __name__ == "__main__":
    sys.exit(main())
