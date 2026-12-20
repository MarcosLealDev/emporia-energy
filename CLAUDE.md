# emporia-energy

Collector (`emporia/collector.py`) pulls Emporia Vue data via PyEmVue into PostgreSQL/TimescaleDB (schema `emporia`). The FastAPI dashboard (`emporia/web.py` + `templates/index.html` + `static/app.js`) reads only from the DB. Both are deployed with Docker Compose on the user's NAS.

## Commands
- Collector: `.venv/bin/python -m emporia.collector` (`--once` = discovery + one live poll + one pass of every history tier)
- Web: `.venv/bin/uvicorn emporia.web:app --port 8080`
- Docker: `docker compose up -d --build`

## Facts verified against the live API (Dec 2026)
- Live data: use `get_device_list_usage_v1(gids, None, "SECOND", "KILOWATT_HOURS")`. The legacy `get_device_list_usage` with `instant=now` returns `usage=None`.
- The v1 reading describes the second about 2 s before its timestamp (`LIVE_SHIFT`).
- v1 `VOLTAGE` and `AMP_HOURS` return per-phase values (`Mains_A`/`Mains_B`) and per-circuit values. Amps = AmpHours × 3600 at the SECOND scale.
- `get_chart_usage` window limits per call: 1S ≤ 1 h, 1MIN ≤ 12 h (16 h fails), 1H ≤ 30 days, 1D ≤ 365 days.
- Retention at Emporia: 1S and 1MIN about 7 days; 1H and 1D since install.
- Mains channel is `1,2,3`. `Balance` is computed by Emporia and not stored; the UI computes Unmonitored itself.
- The Vue 3 shows up twice in `get_devices()` with the same gid (VUE003 for mains, a second entry for circuits). Merge them by gid.

## Constraints
- The PostgreSQL role has `CONNECTION LIMIT 20` (raised from 5 on 2026-12-05), shared with other apps and TimescaleDB background workers. Keep pools small: `COLLECTOR_DB_CONNECTIONS=2`, `WEB_DB_CONNECTIONS=3` (compose default).
- Emporia returns HTTP 429 for every call for several hours a day (seen from 2026-12-16, about 18:55 UTC until 00:00 UTC, probably a daily quota near 50k calls). `Collector.api()` pauses all calls on a 429; `fill()` must never advance the watermark past a failed chunk. The log has an hourly `API calls` line.
- Never commit `.env` or `data/keys.json`.
- The usage tables store kWh per bucket. Conversion to kW: ×3600 for 1 s, ×60 for 1 min, ×1 for 1 h.
