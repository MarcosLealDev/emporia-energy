# Emporia Energy → TimescaleDB + dashboard

Self-hosted collector and web dashboard for the **Emporia Vue** energy monitor. It copies **all** of your
Emporia data into your own PostgreSQL/TimescaleDB, down to 1-second resolution with per-circuit volts and amps,
and serves a fast dashboard modelled on the Emporia app. It runs with Docker Compose on a NAS, home server
or Raspberry Pi (images for `amd64` and `arm64`).

Emporia has no official or local API. This project uses the community library
[PyEmVue](https://github.com/magico13/PyEmVue), which talks to the same cloud API as the Emporia app.

> Not affiliated with or endorsed by Emporia Energy. The cloud API is unofficial and may change.

## Features

- **Everything Emporia has:** on first start it back-fills hourly and daily history since your install,
  plus the last ~7 days of 1-minute and 1-second data. Then it keeps everything up to date, catching up after any downtime.
- **Live data every 3 seconds** for all circuits in a single API call, with volts and amps per circuit and per phase (L1/L2).
- **Your data, your database:** plain SQL tables in TimescaleDB, with compression, retention and a continuous aggregate.
  Query it from Grafana, Home Assistant, notebooks, or anything else.
- **Dashboard** in the style of the Emporia app:
  - Live / Min / Hr / Day / Wk / Mo / Yr ranges, with ‹ › to go back in time.
  - Live view browsable back through all stored 1-second data, in 10-minute windows.
  - Power, amps, volts, energy (kWh) or cost.
  - Circuits sorted by usage with % of total, plus "Unmonitored" (mains minus circuits).
  - Per-circuit and stacked charts, CSV export, dark and light themes, optional login.

## Quick start (all-in-one, with its own database)

```sh
git clone https://github.com/MarcosLealDev/emporia-energy.git
cd emporia-energy
cat > .env <<'EOF'
EMPORIA_USERNAME=you@example.com
EMPORIA_PASSWORD=your-emporia-app-password
POSTGRES_PASSWORD=choose-a-database-password
EOF
docker compose -f docker-compose.standalone.yml up -d
```

Open `http://<host>:8080`. Live data appears within seconds. The full history back-fill runs in the background and takes under an hour.

## Use your existing PostgreSQL/TimescaleDB

`docker-compose.yml` runs only the collector and dashboard, and connects to a TimescaleDB you already run.
The database needs the `timescaledb` extension available. The app creates its own `emporia` schema.

Set these as environment variables (in a `.env` file, or in Portainer, Dockhand or another Compose UI):

| Variable | Required | Default |
|---|---|---|
| `EMPORIA_USERNAME`, `EMPORIA_PASSWORD` | yes | |
| `POSTGRES_HOST`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | yes | |
| `WEB_PORT` (host port for the dashboard) | yes | |
| `POSTGRES_PORT` | | 5432 |
| `DB_NETWORK` (Docker network the containers join to reach the database) | | `timescaledb_default` |
| `DATA_PATH` (Emporia login token and the collector's log files) | | named volume `emporia-data` |
| `IMAGE` | | `marcoslealdev/emporia-energy:latest` |

The optional settings in [`.env.example`](.env.example) also work as variables: `TZ`, `ELECTRICITY_RATE`, `WEB_USER`/`WEB_PASSWORD`, polling, retention and pool sizes. A missing required variable stops the deploy with a message such as `POSTGRES_HOST missing`.

**Reaching the database.** If TimescaleDB runs in Docker on the same host, set `DB_NETWORK` to its network (`docker inspect <db-container>` shows it). Then use `POSTGRES_HOST=<db container name>` and `POSTGRES_PORT=5432`. Containers often can't reach the host's own LAN IP; this is common on Synology. If the database is on another machine, any existing network name works, for example create one with `docker network create timescaledb_default`.

**Data folder.** If you set `DATA_PATH` to a host folder, make it writable by uid 1000 (`chown 1000 <folder>`), and keep it private: it holds your Emporia login token. The collector also writes `logs/collector.log` there (rotated, 25 MB at most), so its history survives redeploys. Set `LOG_FILE=off` to disable it.

**Connection limit.** The services use up to 5 connections (collector 2, dashboard 3). If your role has a low `CONNECTION LIMIT`, raise it as a superuser, for example `ALTER ROLE <role> CONNECTION LIMIT 20;`.

To update: `docker compose pull && docker compose up -d`, or redeploy the stack.

## What gets collected

Measured against the Emporia API (Dec 2026):

| Scale | Emporia keeps | Max per request | How it's collected | Table |
|---|---|---|---|---|
| live (1 s) | – | – | v1 "now" reading, all circuits in one call, every `LIVE_POLL_SECONDS` (3 s) | `usage_1s` |
| 1 second | ~7 days | 1 hour | per-circuit back-fill every 15 min (replaces live samples with exact values) | `usage_1s` |
| 1 minute | ~7 days | 12 hours | per-circuit, every 30 min | `usage_1min` |
| 1 hour | since install | 30 days | per-circuit, hourly | `usage_1h` |
| 1 day | since install | 365 days | per-circuit, hourly | `usage_1d` |
| volts / amps | – | – | every `ELECTRIC_POLL_SECONDS` (20 s), per circuit and per phase | `electric_live` |

The live reading lags real time by about 2 s, and Emporia updates it every 1–3 s. The defaults (3 s live, 20 s volts/amps) use about 40,000 API calls a day, which stays under Emporia's limit of about 50,000 a day (see Caveats); polling faster than that will hit it.

**Database.** Everything is in the `emporia` schema: `devices`, `channels`, `state`, and the hypertables above. Usage is stored as kWh per bucket: multiply by 3600 (1 s) or 60 (1 min) for kW. TimescaleDB features used:
- hypertables
- compression (`segmentby device_gid, channel_num`): 1-second and volts/amps data after 1 day, 1-minute after 8 days, hourly after 45 days
- retention for 1-second and volts/amps data (`RETENTION_1S_DAYS`, default 90, 0 = forever)
- a real-time continuous aggregate `usage_15min`
- `time_bucket` with time zones

1-second data for 17 circuits is about 1.5 M rows a day: about 265 MB until it is compressed, then under 1 MB. Expect roughly 1 GB a year in total with everything kept forever.

Example: daily kWh per circuit for the last 30 days.
```sql
SELECT time_bucket('1 day', u.ts, 'America/New_York') AS day, c.name, round(sum(u.kwh)::numeric, 2) AS kwh
FROM emporia.usage_1h u JOIN emporia.channels c USING (device_gid, channel_num)
WHERE u.ts > now() - interval '30 days'
GROUP BY 1, 2 ORDER BY 1, 3 DESC;
```

## Dashboard notes

- **Units:** Live shows power (kW), amps or volts. Other ranges show energy (kWh) or cost, using the rate from your Emporia app or `ELECTRICITY_RATE`.
- **Live history:** in Live, ‹ steps back in 10-minute windows, as far as 1-second data is kept.
- **`/healthz`:** returns 503 if no live sample has arrived in 2 minutes. Use it for monitoring.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env    # fill in
.venv/bin/python -m emporia.collector            # --once for a single pass, -v for debug logs
.venv/bin/uvicorn emporia.web:app --port 8080
```

Building and publishing a multi-arch image: `./scripts/push-image.sh` (set `REPO=<you>/emporia-energy` to push to your own Docker Hub). It tags `latest` and the commit, and on a release tag `vX.Y.Z` also `X.Y.Z` and `X.Y`, so you can pin a version with `IMAGE=marcoslealdev/emporia-energy:0.1`.

Contributions and issue reports are welcome, especially from owners of other Emporia devices (Vue 2, smart plugs, EV chargers, batteries), since this was developed against a single Vue 3.

## Caveats

- PyEmVue is unofficial. Emporia can change or throttle its API at any time. Live polling backs off automatically, up to 2 minutes, after errors.
- **HTTP 429 (too many requests).** If Emporia answers 429, the collector pauses every API call (60 s, doubling up to 5 min), logs it once, and retries the missed history from the same point once calls are accepted again, so nothing is skipped. Per-second and per-minute data can be re-fetched for about 7 days; live volts/amps cannot. Once an hour the log shows how many API calls were made (`API calls 14:00 UTC: ...`). On the author's install Emporia started blocking all calls for several hours a day (about 19:00 to midnight UTC) after roughly 50,000 calls (2 s live + 10 s volts/amps is about 64,000 a day). The defaults now stay under that; if you lower `LIVE_POLL_SECONDS` or `ELECTRIC_POLL_SECONDS`, watch the hourly `API calls` log line.
- The legacy `getDeviceListUsages` endpoint returns empty data for "now". This project uses the v1 endpoint for live data and `getChartUsage` for history.

## License

[MIT](LICENSE)
