# Modular Energy Control Refactor

## Summary
Replace the current single-file GoodWe/AlphaESS/Amber controller with a built-in module registry driven by one YAML config file. The new core will model a site as: one active market module, zero or more battery modules, zero or more inverter modules, one control policy, one allocator, and one or more event sinks. This is a deliberate soft break: update control, ingest, API, and UI to the new normalized event/config model in the same refactor, and aggressively remove legacy-only code and config aliases rather than preserving them.

## Implementation Changes
- Introduce a small domain core with normalized types:
  - `SiteSnapshot`: timestamped aggregate view containing `market`, `batteries[]`, `inverters[]`, and computed site totals.
  - `MarketSignal`: current import/export economics and freshness from the single active market module.
  - `BatteryState`: normalized telemetry plus optional command capability flag/interface.
  - `InverterState` and `InverterCommand`: normalized telemetry and actuation for each controllable inverter.
  - `PolicyDecision`: site-level target generation/export intent plus reasoning.
  - `AllocationPlan`: per-inverter targets produced from the aggregate decision.
- Split runtime responsibilities into built-in module categories loaded from a registry:
  - `market` modules: first migrated implementation is Amber.
  - `battery` modules: first migrated implementation is AlphaESS.
  - `inverter` modules: first migrated implementation is GoodWe Modbus.
  - `policy` module: migrate the current export-cost guard logic into a vendor-neutral policy that reads normalized market, battery, and inverter/site totals.
  - `allocator` module: first implementation distributes the aggregate target across enabled inverters proportionally by configured capacity, skipping unavailable devices.
  - `sink` modules: event-file exporter first, with ingest consuming the new schema.
- Keep battery control extensible but inactive in v1:
  - Define optional battery command interfaces in the core.
  - Do not actively command batteries in the first migrated policy; AlphaESS remains telemetry-only under the new abstraction.
- Replace `.env` as the main config surface with YAML:
  - Add a single YAML config describing enabled modules, device instances, polling cadence, policy parameters, allocator settings, event sinks, API/UI settings, and per-device priorities/capacities.
  - Keep `.env` only for secrets and environment-specific overrides referenced from YAML.
  - Remove legacy alias handling and drifted keys as part of the refactor rather than carrying them forward.
- Normalize the event contract and update downstream consumers together:
  - Replace `sources.amber|alpha|goodwe` with a generic event structure that records module instances by role/id plus aggregate site totals and the final policy/allocation/actuation results.
  - Update `ingest_to_sqlite.py`, `api_server.py`, and `ui_server.py` to consume the new event shape.
  - Make the UI render modules dynamically from the event payload instead of assuming one Amber, one Alpha, and one GoodWe section.
- Aggressive cleanup during the migration:
  - Delete dead config aliases and one-off compatibility branches that only exist for the old architecture.
  - Remove unused code paths discovered during migration rather than wrapping them in the new abstractions.
  - Update startup scripts and systemd units to launch the new config-driven controller entrypoint instead of `control.py` directly.

## Public Interfaces / Config
- New primary config interface is YAML, with these top-level sections:
  - `site`
  - `market`
  - `batteries`
  - `inverters`
  - `policy`
  - `allocator`
  - `sinks`
  - `api`
  - `ui`
- Module entries are selected by built-in `type` names from a registry and must include stable `id` values.
- Policy output is site-level, not per-device:
  - policy emits one aggregate target
  - allocator converts it into per-inverter commands
- Event schema becomes generic and instance-based:
  - `modules` keyed by role/id
  - `site` aggregate totals
  - `decision` for policy output
  - `allocation` for per-inverter targets
  - `actuation` for command attempts/results

## Test Plan
- Add unit tests for normalized adapters:
  - Amber to `MarketSignal`
  - AlphaESS to `BatteryState`
  - GoodWe runtime/limit reads to `InverterState`
- Add unit tests for the vendor-neutral policy:
  - export allowed
  - export costly
  - stale market data
  - stale battery data
  - no battery present
  - multiple inverter capacity totals
  - battery near full / charging / discharging behaviors migrated from current logic
- Add unit tests for the allocator:
  - proportional split by capacity
  - disabled/unavailable inverter exclusion
  - rounding and clamping to inverter limits
- Add integration tests for event flow:
  - controller emits new schema
  - ingest stores it
  - API returns it
  - UI renders multiple module instances
- Add config validation tests:
  - invalid module type
  - duplicate ids
  - missing required secrets
  - missing active market module
  - zero controllable inverters
- Run a migration parity check against captured current data:
  - with one Amber, one AlphaESS, and one GoodWe configured, the new policy/allocator should produce materially equivalent GoodWe target percentages to the current controller for the same input snapshots.

## Assumptions
- First pass supports the generic framework plus migrated GoodWe, AlphaESS, and Amber modules only; no new vendor drivers are added yet.
- Only one market/economic source is active at a time in v1.
- Multi-inverter support is real in v1; policy is aggregate and allocator distributes commands.
- Battery abstraction includes an optional command interface now, but no battery commands are exercised by the first migrated policy.
- FastAPI, SQLite ingestion, and the existing web UI remain in the product, but their payload contract changes to the new generic schema.
- This refactor is allowed to break the current `.env` and old event schema; legacy compatibility layers are intentionally out of scope.
