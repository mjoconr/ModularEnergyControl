# Implementation Sequence For Modular Energy Control Refactor

## Summary
Execute the refactor in dependency order: lock the new config and event contracts first, build the modular core second, migrate the current GoodWe/AlphaESS/Amber behavior into that core third, then switch ingest/API/UI to the new schema, and only after that remove the legacy controller/config paths. The critical path is `control.py` event production first, then `ingest_to_sqlite.py` persistence, then `api_server.py` and `ui_server.py` consumption.

## Progress
- Completed: phase 1 contract surface
  - Added normalized domain contracts, generic event serialization, YAML config loading/validation, and the module registry scaffold under `modular_control/`.
  - Added `config.example.yaml` and contract tests.
- Completed: phase 2 legacy parity fixtures
  - Added a preserved legacy decision-model harness plus fixture cases covering current control behaviors that must survive the migration.
- Completed: phase 3 bootstrap and module loading
  - Added built-in module descriptors, built-in registry wiring, and config-driven runtime bootstrap for the first-party module types.
- Completed: phase 4 modular orchestration runtime
  - Added an explicit modular controller pipeline that polls modules, builds site snapshots, runs policy and allocation, applies commands, and emits generic events.
- Completed: phase 5 migrate device/provider implementations
  - Added Amber market, AlphaESS battery, and GoodWe inverter runtime modules behind the new interfaces, plus runtime-registry wiring and adapter tests.
- Completed: phase 6 migrate policy implementation
  - Replaced the policy placeholder with a real normalized-site policy module and validated it against the preserved legacy parity fixtures.
- Completed: phase 7 implement allocator
  - Replaced the allocator placeholder with the first proportional-capacity allocator and validated single-inverter and multi-inverter distribution behavior.
- Completed: phase 8 replace legacy event emitter
  - Locked the generic event JSON contract and added a runnable modular control-loop entrypoint that emits it through the modular sink path.
- Completed: phase 9 migrate ingest/API/UI
  - Updated ingest to dedupe/slim generic events and added API/UI normalization so downstream presentation works from the new `modules` and `site` structure.
- Completed: phase 10 switch startup and deployment surfaces
  - Switched the control startup path to the modular runner and added the default YAML config used by local and service entrypoints.
- Completed: phase 11 cleanup
  - Cleaned the repo surface so YAML/modular startup is primary, synced example config, and explicitly kept `control.py` only as a temporary migration reference.
- Completed: phase 12 docs and migration guidance
  - Rewrote the README around the modular runtime, YAML config, generic event schema, and the current migration status of retained legacy code.

## Sequence
1. Define the new contracts before moving code. Completed.
Create the YAML config schema, normalized runtime types, module registry API, and generic event schema in one pass. This phase must produce decision-complete definitions for `SiteSnapshot`, `MarketSignal`, `BatteryState`, `InverterState`, `PolicyDecision`, `AllocationPlan`, and the generic event payload so later phases do not invent their own shapes.

2. Capture current behavior as migration fixtures. Completed.
Record representative current-loop inputs and outputs for the single GoodWe + AlphaESS + Amber setup, including export-allowed, export-costly, stale-market, stale-battery, charging, full-battery, and discharge-avoidance cases. These fixtures become parity tests for the new policy and prevent behavior drift while the architecture changes.

3. Build the config system and bootstrap path. Completed.
Add the YAML loader, validation, environment-secret resolution, and startup bootstrap that instantiates modules by `type` and `id` from a built-in registry. The bootstrap must support one active market module, multiple battery modules, multiple inverter modules, one policy, one allocator, and one or more sinks.

4. Extract the modular core runtime. Completed.
Create the orchestration loop that polls modules, builds a `SiteSnapshot`, runs the policy, runs the allocator, executes per-inverter commands, and emits a generic event. This replaces the monolithic `main()` logic with a pipeline whose stages are explicit and individually testable.

5. Port the current device/provider implementations behind the new interfaces. Completed.
Wrap Amber as the first market module, AlphaESS as the first battery module, and GoodWe Modbus as the first inverter module. Port their current polling, normalization, stale-data handling, and write semantics without changing behavior intentionally in this phase.

6. Migrate the existing control rules into a vendor-neutral policy. Completed.
Reimplement the export-cost guard, stale-source fail-safe behavior, charge-seek behavior, grid feedback, import bias, and full-battery discharge avoidance against normalized site data rather than AlphaESS/GoodWe-specific fields. The policy output must be aggregate site intent only, not per-device commands.

7. Implement the allocator for multi-inverter dispatch. Completed.
Add the first allocator that splits the aggregate target across enabled inverters by configured capacity and priority, clamps each command to device limits, and skips unhealthy or unavailable devices. The allocator must preserve single-inverter behavior when only one inverter is configured.

8. Replace the legacy event emitter with the new generic schema. Completed.
Emit one event format only: generic modules by role/id, aggregate site totals, policy decision, allocation plan, and actuation results. Do not preserve `sources.amber`, `sources.alpha`, or `sources.goodwe`; downstream services are updated in later phases instead.

9. Migrate ingest, API, and UI to the new schema. Completed.
Update persistence and dedupe logic to work from generic module records and aggregate site fields instead of hard-coded Amber/Alpha/GoodWe paths. Update the API to return the new event shape unchanged, and update the UI to render market, battery, and inverter cards dynamically from the payload rather than assuming exactly one of each current module.

10. Switch startup and deployment surfaces to the new entrypoint. Completed.
Replace the current direct `control.py` startup path with the config-driven modular runner in the shell script and systemd units. At this point, the YAML file becomes the primary operational contract and `.env` is limited to secrets and environment-local overrides.

11. Perform aggressive cleanup only after the new path is live. Completed.
Delete legacy env aliases, stale toggles, hard-coded module names, dead helper code, and compatibility branches that only served the old monolith. Remove config drift at the same time, including undocumented or obsolete keys, rather than carrying them into the new architecture.

12. Finalize docs and migration guidance. Completed.
Rewrite the README around the YAML configuration model, module roles, event schema, and first-party built-in module types. Include one canonical single-site example and one multi-inverter example so the target operating model is unambiguous.

## Public Interfaces / Types To Lock Early
- YAML top-level sections: `site`, `market`, `batteries`, `inverters`, `policy`, `allocator`, `sinks`, `api`, `ui`.
- Every configured module entry must have stable `id`, built-in `type`, `enabled`, and module-specific settings.
- Policy input is normalized site state; policy output is a site-level target plus reasoning.
- Allocator input is policy output plus inverter inventory; allocator output is per-inverter commands.
- Event payload must contain generic module data, aggregate site data, `decision`, `allocation`, and `actuation`.

## Test Plan And Exit Criteria
- Contract tests pass for config parsing, registry loading, and event serialization.
- Adapter tests pass for Amber normalization, AlphaESS normalization, and GoodWe read/write normalization.
- Policy parity tests pass against captured fixtures from the current controller for the current single-site setup.
- Allocator tests pass for one inverter, multiple inverters, disabled inverter, unavailable inverter, and command clamping scenarios.
- End-to-end tests confirm: modular controller emits events, ingest stores them, API serves them, and UI renders them without hard-coded source names.
- Cutover is complete only when the repo has one primary runtime path, one primary config model, and no remaining production dependency on legacy `sources.amber|alpha|goodwe` event fields.

## Assumptions
- First implementation only ships built-in registry-loaded modules, not external plugin discovery.
- Only one market module is active at runtime in v1.
- Battery modules expose optional command capability in the interface, but the first migrated policy does not actively command batteries.
- The first allocator is proportional-by-capacity with support for device priority and health-based exclusion.
- This sequence assumes a soft break is acceptable: old `.env`-only startup and old event consumers are replaced rather than preserved.
