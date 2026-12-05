# Emporia Energy → TimescaleDB + dashboard

Collects all data from an Emporia Vue energy monitor (through the unofficial
[PyEmVue](https://pypi.org/project/pyemvue/) cloud API; Emporia has no official or local API) into
PostgreSQL/TimescaleDB, and serves a web dashboard modelled on the Emporia app.

## What gets collected

Measured against the live Emporia API (Dec 2026):

| Scale | Emporia keeps | Max per request | How we collect | Table |
|---|---|---|---|---|
| live (1 s) | – | – | v1 "now" reading, all circuits in one call, every `LIVE_POLL_SECONDS` (2 s) | `usage_1s` |
| 1 second | ~7 days | 1 hour | per-circuit back-fill every 5 min (overwrites the live samples with exact values) | `usage_1s` |
| 1 minute | ~7 days | 12 hours | per-circuit, every 5 min | `usage_1min` |
| 1 hour | since install | 30 days | per-circuit, hourly | `usage_1h` |
| 1 day | since install | 365 days | per-circuit, hourly | `usage_1d` |
| volts / amps | – | – | every `ELECTRIC_POLL_SECONDS` (10 s), per circuit and per phase (L1/L2) | `electric_live` |

The live reading lags real time by about 2 s, and Emporia updates it every 1–3 s. Polling faster than 1–2 s gains nothing.

All tables are in the `emporia` schema (`devices`, `channels`, `state`, plus the hypertables above).
TimescaleDB features used:
- hypertables
- compression with `segmentby device_gid, channel_num`, applied to data older than 8 days (2 days for `electric_live`)
- retention for 1-second and volts/amps data (`RETENTION_1S_DAYS`, default 90)
- the continuous aggregate `usage_15min` (real-time) built on `usage_1min`
- `time_bucket` with time zones for the charts

Storage: 1-second data for 17 circuits is about 1.5 M rows a day before compression.

On first start the collector back-fills everything Emporia still has. The hour and day history takes about 3 minutes, and the 7 days of 1-second history takes about 20 minutes. After that it only fills gaps. If it was down for a few days, it catches up on 1-second data as far as Emporia's 7-day limit allows.

## Dashboard

`http://<nas>:8080`

- **Range bar:** Live / Min / Hr / Day / Wk / Mo / Yr. Use ‹ › to step back through earlier periods.
- **Live history:** in Live, ‹ steps back in 10-minute windows (second-by-second chart, table of average values) as far as 1-second data is kept: about a week from Emporia's backfill, then up to `RETENTION_1S_DAYS` as the collector keeps running.
- **Units:**
  - Live: Power (kW), Amps or Volts.
  - Other ranges: Energy (kWh) or Cost (uses the rate set in the Emporia app, or `ELECTRICITY_RATE`).
- **Circuit table:** Total Usage, each circuit sorted with its % of the total, and Unmonitored (mains minus the sum of the circuits).
- **Charts:** click a circuit to chart it. Tick **All circuits** for a stacked chart.
- **CSV:** exports the current period for every circuit.
- **Theme:** dark or light.
- **`/healthz`:** returns 503 if no live sample has arrived in the last 2 minutes.

## Deploy on the NAS (Docker Compose)

The image is published on Docker Hub as `marcoslealdev/emporia-energy` for `linux/amd64` and `linux/arm64`. Each push is tagged `latest` and with the git commit.

**Publish a new image** (on the Mac, in a normal Terminal window, after `docker login`):
```sh
./scripts/push-image.sh
```

**On the NAS (Dockhand or any Compose UI):** create a stack from `docker-compose.yml` and set the settings as environment variables of the stack. No `.env` file is needed.

| Variable | Required | Default |
|---|---|---|
| `EMPORIA_USERNAME`, `EMPORIA_PASSWORD` | yes | |
| `POSTGRES_HOST`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | yes | |
| `WEB_PORT` (host port for the dashboard; pick a free one) | yes | |
| `POSTGRES_PORT` | | 5432 |
| `DB_NETWORK` (Docker network of the TimescaleDB container) | | `timescaledb_default` |
| `WEB_DB_CONNECTIONS` / `COLLECTOR_DB_CONNECTIONS` | | 3 / 2 |
| `DATA_PATH` (where the Emporia token is kept) | | named volume `emporia-data` |
| `IMAGE` (pin a version, e.g. `marcoslealdev/emporia-energy:<commit>`) | | `marcoslealdev/emporia-energy:latest` |

The optional settings in `.env.example` (`TZ`, `ELECTRICITY_RATE`, `WEB_USER`/`WEB_PASSWORD`, polling and retention) also work as variables. A missing required variable stops the deploy with a message such as `POSTGRES_HOST missing`. If you set `DATA_PATH` to a host folder, make it writable by uid 1000 (`chown 1000 <folder>`).

The containers join the TimescaleDB container's Docker network (`DB_NETWORK`), so set `POSTGRES_HOST` to that container's name (e.g. `timescaledb`) and `POSTGRES_PORT=5432`. On a Synology NAS, containers usually can't reach the NAS's own LAN IP. To update, pull the new image and redeploy the stack. From a shell, the same works with `docker compose pull && docker compose up -d`, where Compose also reads a `.env` file next to the compose file if one exists.

### PostgreSQL connection limit

If your database role has a low `CONNECTION LIMIT`, remember that other apps and TimescaleDB background workers count against it too. The defaults here need 3: `COLLECTOR_DB_CONNECTIONS=2` and `WEB_DB_CONNECTIONS=1`. To give the services more headroom, raise the limit as a superuser:

```sql
ALTER ROLE <your_role> CONNECTION LIMIT 20;
```

## Run locally (development)

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m emporia.collector            # or --once for a single pass
.venv/bin/uvicorn emporia.web:app --port 8080
```

## Caveats

- PyEmVue is unofficial. Emporia can change or throttle its API at any time. Live polling backs off automatically, up to 2 minutes, after errors.
- The legacy `getDeviceListUsages` endpoint returns empty data for "now". This project uses the v1 endpoint for live data and `getChartUsage` for history.
