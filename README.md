# Modular Energy Control

This project now runs through a **modular YAML-configured control runtime**.

The first migrated runtime still uses:
- **Amber** as the market-price module
- **AlphaESS OpenAPI** as the battery telemetry module
- **GoodWe Modbus-TCP** as the inverter control module

It is designed to avoid paying to export while moving toward a generic multi-device architecture.

---

## Quick start

### 1) Install requirements
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
````

### 2) Create `.env`

Copy `env.example` to `.env` and fill in the required secrets/device values. The modular runtime loads `config.yaml` and resolves secrets from `.env`.

* `AMBER_API_KEY`
* `AMBER_SITE_ID`
* `GOODWE_HOST`
* `GOODWE_UNIT`
* `ALPHAESS_APP_ID`
* `ALPHAESS_APP_SECRET`
* `ALPHAESS_SYS_SN` (or use the numeric index shortcut)

```bash
cp env.example .env
nano .env
```

### 3) Create `config.yaml`

`config.example.yaml` is the committed template. Copy it to `config.yaml` and edit that copy for the site. `config.yaml` is gitignored so plant settings are not published.

```bash
cp config.example.yaml config.yaml
```

### 4) Run

`start.sh` exports variables from `.env` and runs the modular controller:

```bash
./start.sh
```

Or run directly (make sure env vars are exported):

```bash
set -a; source .env; set +a
python3 modular_control_runner.py --config config.yaml
```

### 5) Emergency 'turn limiter off'

`tools/manual/turnoff.py` writes register 256 back to 100%.

```bash
python3 tools/manual/turnoff.py --host 192.168.1.10 --port 502 --unit 247 --value 100
```

### 6) Install systemd services

Use the generated systemd installer instead of copying unit files by hand:

```bash
sudo python3 tools/manual/manage_systemd.py install
```

To install and start the full stack immediately:

```bash
sudo python3 tools/manual/manage_systemd.py install --start
```

---

## Current Status

- The modular runtime is the primary startup path.
- `control.py` is still retained as a migration reference because the migrated Amber, AlphaESS, and GoodWe adapters currently reuse proven implementations from it.
- legacy and manual development utilities have been moved under `tools/` so the repo root stays focused on live runtime entrypoints.
- Event production now uses the generic `site` / `modules` / `decision` / `allocation` / `actuation` schema.

## Runtime Model

The current modular runtime is structured as:

- one active `market` module
- zero or more `battery` modules
- zero or more `inverter` modules
- one `policy` module
- one `allocator` module
- one or more `sink` modules

The first migrated built-in module types are:

- `market`: `amber`
- `battery`: `alphaess_openapi`
- `inverter`: `goodwe_modbus`
- `policy`: `site_export_cost_guard`
- `allocator`: `proportional_capacity`
- `sink`: `json_event_file`

The primary runtime files are:

- `config.example.yaml`: committed configuration template
- `config.yaml`: local plant configuration, not committed
- `modular_control_runner.py`: modular controller entrypoint
- `modular_control/`: contracts, bootstrap, runtime, built-ins, policy, allocator, adapters

## Event Schema

The controller now emits schema `2` events shaped like:

- `site`
  - aggregate totals such as generation, load, battery charge/discharge, grid import/export
- `modules.market`
  - active market module snapshots keyed by module id
- `modules.batteries`
  - normalized battery module snapshots keyed by module id
- `modules.inverters`
  - normalized inverter module snapshots keyed by module id
- `decision`
  - site-level policy output
- `allocation`
  - per-inverter target distribution
- `actuation`
  - command attempt results

`ingest_to_sqlite.py`, `api_server.py`, and `ui_server.py` now understand this schema. The API/UI still synthesize a compatibility `sources` view internally so existing presentation code continues to work during migration.

## Config Model

`config.yaml` on each machine is the operational config, copied from `config.example.yaml`. The expected top-level sections are:

- `site`
- `market`
- `batteries`
- `inverters`
- `policy`
- `allocator`
- `sinks`
- `api`
- `ui`

`.env` is now for secrets and environment-local values referenced by the YAML file. It is no longer the primary structure for the controller itself.

## What the Controller Does

The migrated policy currently preserves the existing export-cost control behavior. Every loop, it:

1. Fetches market prices from the active market module

For the current Amber module:
- `import` = cents/kWh you pay
- `feedIn` = cents/kWh you receive (can be negative)

2. Computes:

* `export_costs = (feedIn > EXPORT_COST_THRESHOLD_C)`

  * Default threshold is `0.0c`
  * In the current policy/fixtures, positive `feedIn` is treated as the "export costly" side of the threshold.

* If you want the controller to start limiting only above a higher feed-in price, raise `EXPORT_COST_THRESHOLD_C` (for example `1.0`).

3. Applies fail-safe behaviour

* If Amber is stale/unavailable beyond `AMBER_MAX_STALE_SEC`, the script assumes exporting **may** be costly.
* If exporting is assumed costly AND AlphaESS data is stale/unavailable, the default behavior is to fail closed toward **0%** output to avoid accidental export.
* You can optionally configure a short stale-data hold window to keep using a conservative last-known AlphaESS-derived target during brief AlphaESS outages.

---

## Control behaviour when export would cost money

When `export_costs=True` (i.e. `feedIn > EXPORT_COST_THRESHOLD_C`), the controller aims to keep **grid export near zero** by limiting the GW5000 to roughly:

* **target PV** ≈ `pload + battery_charge` (then trimmed using `pGrid` feedback)
* a small **import bias** is applied to avoid tiny accidental exports *only when the battery is full* (`ALPHAESS_GRID_IMPORT_BIAS_W`).
* when the battery is not full, bias defaults to 0 (`ALPHAESS_GRID_IMPORT_BIAS_W_WHEN_NOT_FULL`) to avoid encouraging battery discharge.

This naturally does what you want near full battery: as the battery charge tapers down, `battery_charge` drops, so the target drops and the GW5000 backs off automatically — no extra “near‑full SOC” threshold is required.

Optional “auto charge headroom” (helps charging start / continue when the battery isn’t full):

* If `SOC < ALPHAESS_AUTO_CHARGE_BELOW_SOC_PCT` and `ALPHAESS_AUTO_CHARGE_W > 0`, the controller will assume the battery can absorb up to `ALPHAESS_AUTO_CHARGE_W` (clamped by `ALPHAESS_AUTO_CHARGE_MAX_W`) **only when the battery is idle/discharging** and will leave PV headroom accordingly.
  * This is intentionally a **kick‑start** (avoids a “never starts charging” equilibrium).
  * It will **not** keep forcing extra headroom once the battery is already charging — important near full SOC where the battery naturally tapers charge power.
* Set `ALPHAESS_AUTO_CHARGE_W=0` to disable this behaviour.

### Stale AlphaESS fallback

When `export_costs=True` and AlphaESS goes stale, the safest default is still to fail closed.

For brief AlphaESS outages, you can enable a conservative stale hold in YAML:

* `stale_hold_last_target_sec`
  * extra seconds to keep using a stale Alpha-derived target after `max_stale_sec` has been exceeded
* `stale_hold_max_soc_pct`
  * only use stale hold when the last known battery SOC is below this threshold
* `stale_hold_derate_pct`
  * derate the last good Alpha-derived target by this percentage during the stale hold
* `stale_hold_charge_cap_w`
  * cap the assumed battery absorption during stale hold

Recommended starting point:

* `stale_hold_last_target_sec: 120`
* `stale_hold_max_soc_pct: 90`
* `stale_hold_derate_pct: 15`
* `stale_hold_charge_cap_w: 5000`

This keeps the controller conservative during short AlphaESS outages while avoiding an immediate drop to zero output.


### Charge-seek (recommended)

When **export would cost money**, using `measured_charge` as the desired charge rate can "lock" the PV limit at whatever the battery happens to be charging at (e.g. 55 W), even though the battery could accept more if you briefly provide additional surplus.

The **charge-seek** loop avoids that by maintaining a slowly-adapting **offset** above the measured charge
(so we don’t get stuck at an under-reported `measured_charge` value):

* If the battery is charging and grid export is **at/below** `ALPHAESS_EXPORT_ALLOW_W`, it gently increases the offset.
* If grid export rises **above** `ALPHAESS_EXPORT_ALLOW_W`, it backs the offset down quickly.
* When the battery is full, it resets the offset to 0.

Tune with:

* `ALPHAESS_EXPORT_ALLOW_W` (default 50) — set to `0` for *strict* zero-export behaviour.
* `ALPHAESS_CHARGE_SEEK_INTERVAL_SEC` (default 10)
* `ALPHAESS_CHARGE_SEEK_STEP_W` (default 100)
* `ALPHAESS_CHARGE_SEEK_MAX_W` (default = `ALPHAESS_AUTO_CHARGE_MAX_W`) — absolute cap on desired charge
* `ALPHAESS_CHARGE_SEEK_MAX_OFFSET_W` (default 1500) — cap on how far above measured charge we will “seek”
* `ALPHAESS_CHARGE_SEEK_MAX_STEP_W` (default 2000)
* `ALPHAESS_CHARGE_SEEK_REDUCE_GAIN` (default 1.0)

If you see export spikes, reduce `ALPHAESS_CHARGE_SEEK_STEP_W` and/or increase `ALPHAESS_CHARGE_SEEK_INTERVAL_SEC`.


## When export does NOT cost money

If `export_costs=False`, the controller requests **100% output**.

Whether it also disables GoodWe’s export limit function depends on:

* `GOODWE_ALWAYS_ENABLED=1` (default): keep limiting enabled but set % to 100
* `GOODWE_ALWAYS_ENABLED=0`: disable export limiting when export is allowed

---

## Sign conventions (important)

AlphaESS values can have different sign conventions depending on firmware/endpoint.

This script normalises internally to:

* `pBat`: **+ charging**, **- discharging**
* `pGrid`: **+ import**, **- export**

If your readings look backwards in logs, flip:

* `ALPHAESS_PBAT_POSITIVE_IS_CHARGE`
* `ALPHAESS_PGRID_POSITIVE_IS_IMPORT`

There is also an optional safety net:

* `ALPHAESS_PGRID_AUTODETECT` (default 1) — tries to infer the pGrid sign from a simple power balance and
  correct it for control decisions. This helps if the sign is mis-set, but it’s still best to configure
  `ALPHAESS_PGRID_POSITIVE_IS_IMPORT` correctly so logs are intuitive.

Example:
If the log shows `pgrid=+200W` while you are clearly exporting, set:
`ALPHAESS_PGRID_POSITIVE_IS_IMPORT=0`

---

## GoodWe registers and modes

Two limiter modes exist:

### `GOODWE_EXPORT_LIMIT_MODE=active_pct` (recommended)

* Writes the active power limit percentage into:

  * `GOODWE_ACTIVE_PCT_REG` (default 256)
* Also writes `GOODWE_EXPORT_SWITCH_REG` (default 291) on/off

### `GOODWE_EXPORT_LIMIT_MODE=pct`

* Writes the percentage into:

  * `GOODWE_EXPORT_PCT_REG` (default 292)
  * `GOODWE_EXPORT_PCT10_REG` (default 293) as % × 10
* Also writes `GOODWE_EXPORT_SWITCH_REG` (default 291) on/off

---

## Modbus reliability / reconnect

The Modbus client includes:

* Compatibility across pymodbus versions (`unit=` vs `slave=` vs `device_id=`)
* Auto-reconnect on common socket errors (Broken pipe, reset, timeout, etc.)

Tune with:

* `MODBUS_RECONNECT_ON_ERROR`
* `MODBUS_RECONNECT_MIN_BACKOFF_SEC`
* `MODBUS_RECONNECT_MAX_BACKOFF_SEC`

---

## Tuning / troubleshooting

### `It keeps limiting even when feedIn is positive`

* Confirm your pricing sign:

  * the current modular policy treats `feedIn > EXPORT_COST_THRESHOLD_C` as the limiting condition
  * if your tariff semantics are the opposite, the code and fixtures need to be changed together
* `EXPORT_COST_THRESHOLD_C` should usually be `0.0`

### `pGrid looks wrong`

Flip `ALPHAESS_PGRID_POSITIVE_IS_IMPORT`.

### `Battery never shows charging/discharging correctly`

Flip `ALPHAESS_PBAT_POSITIVE_IS_CHARGE` or adjust `ALPHAESS_PBAT_IDLE_THRESHOLD_W`.

### `Too many writes / oscillation`

Increase:

* `MIN_SECONDS_BETWEEN_WRITES`
* `LIMIT_SMOOTHING`
* `MIN_PCT_STEP`

### Enable deeper logs

Set:

* `DEBUG=1`

### Log files + rotation

By default, each process writes a rotating log file into `./logs/` (e.g. `logs/control.log`) and also logs to stdout.
Default rotation is size-based so logs don’t grow unbounded. You can also switch to time-based rotation (for example, daily) so lower-volume logs still roll regularly.

Settings (all optional):

* `LOG_DIR` (default `logs`)
* `LOG_ROTATION_MODE` (`size` default, or `time`)
* `LOG_MAX_BYTES` (default 5242880 = 5MB)
* `LOG_WHEN` (only for `LOG_ROTATION_MODE=time`, default `midnight`)
* `LOG_INTERVAL` (only for `LOG_ROTATION_MODE=time`, default `1`)
* `LOG_BACKUP_COUNT` (default 5)
* `LOG_TO_STDOUT` (default 1)
* `LOG_LEVEL` (default `INFO`, or `DEBUG` when `DEBUG=1`)

---

## Safety Note

This controller can materially affect inverter output.
Test carefully, start with conservative settings, and monitor logs when making changes.

---

## Stack (JSON export ➜ SQLite ➜ API+SSE ➜ UI)

The deployed stack is:

1. `modular_control_runner.py` writes one JSON event per loop into `export/events`
2. `ingest_to_sqlite.py` imports those events into SQLite
3. `api_server.py` serves the event stream and stored history
4. `ui_server.py` serves the live UI

### Run Without systemd

In one terminal:

```bash
set -a; source .env; set +a
python3 modular_control_runner.py --config config.yaml
```

In a second terminal:

```bash
set -a; source .env; set +a
python3 ingest_to_sqlite.py
```

In a third terminal:

```bash
set -a; source .env; set +a
python3 api_server.py
```

In a fourth terminal:

```bash
set -a; source .env; set +a
python3 ui_server.py
```

### Controlling SQLite Size

`ingest_to_sqlite.py` can:

- keep full events for a bounded window: `INGEST_RETENTION_FULL_HOURS`
- delete very old rows: `INGEST_RETENTION_DELETE_AFTER_DAYS`
- de-duplicate near-identical events: `INGEST_DEDUP_ENABLED`
- keep periodic heartbeat rows: `INGEST_DEDUP_FORCE_SEC`
- tune dedupe sensitivity: `INGEST_DEDUP_WATT_STEP`, `INGEST_DEDUP_PRICE_STEP`, `INGEST_DEDUP_SOC_STEP`

To compact the database file:

```bash
set -a; source .env; set +a
python3 ingest_to_sqlite.py --vacuum
```

### React UI Offline (No CDN)

The main UI (`/`) is a React page, but `ui_server.py` does not require a build step.

By default, it tries to load React + ReactDOM from **local vendor files** first:

- `ui_static/vendor/react.production.min.js`
- `ui_static/vendor/react-dom.production.min.js`

If those files are missing, it falls back to loading them from a public CDN.

To run fully offline, copy those two files into `ui_static/vendor/` (you can download them once on any machine with internet access, then copy them to the Pi).

The classic UI at `/classic` never uses a CDN.

If you **never** want the UI to reach out to the internet, set:

- `UI_REACT_CDN_FALLBACK=0`

With that setting, the React UI will only load from local vendor files; if they are missing you can still use `/classic`.

Then open:

- UI: `http://<pi-ip>:8000/`
  - By default the UI server **reverse-proxies** `/api/*` to the API on `127.0.0.1:8001`, so your browser stays same-origin (no CORS, and no 127.0.0.1 pitfall).
- API health (from the Pi): `http://127.0.0.1:8001/api/health`
  - To expose the API on your LAN: set `API_HOST=0.0.0.0` and (if the browser connects directly) set `UI_PROXY_API=0`, `UI_API_BASE=http://<pi-ip>:8001`, and `API_CORS_ORIGINS=http://<pi-ip>:8000`.

### Notes

- Atomic export is preserved: the controller writes `*.json.tmp` then renames to `*.json`
- Import is idempotent because events have stable `event_id` values
- CORS is only required when `UI_PROXY_API=0`

---

## systemd

Use `tools/manual/manage_systemd.py` to generate, install, or remove the systemd units with the correct repo path, `.env` path, and service user/group.

Preview the generated unit files:

```bash
python3 tools/manual/manage_systemd.py render
```

Install them as system services:

```bash
sudo python3 tools/manual/manage_systemd.py install
```

Install and start the stack:

```bash
sudo python3 tools/manual/manage_systemd.py install --start
```

Install for a specific service account:

```bash
sudo python3 tools/manual/manage_systemd.py --service-user pi --service-group pi install --start
```

Remove installed units cleanly:

```bash
sudo python3 tools/manual/manage_systemd.py remove
```

The script writes:

- `modular-energy-control.service`
- `modular-energy-ingest.service`
- `modular-energy-api.service`
- `modular-energy-ui.service`
- `modular-energy-stack.target`

Default install behavior:

- installs into `/etc/systemd/system`
- runs `systemctl daemon-reload`
- enables `modular-energy-stack.target`

You can override paths with:

- `--install-dir`
- `--env-file`
- `--systemd-dir`
- `--service-user`
- `--service-group`

## Migration Notes

- `control.py` is not the primary runtime anymore.
- The modular runtime still reuses proven Amber, AlphaESS, and GoodWe implementations from `control.py`.
- The API/UI compatibility layer still synthesizes a legacy-style `sources` view internally.
- The remaining migration work is mostly documentation and eventual retirement of the legacy reference path once the modular adapters no longer import it.
