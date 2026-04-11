from __future__ import annotations

import tempfile
import unittest
from datetime import timezone
from importlib.util import find_spec
from pathlib import Path

from modular_control import (
    ActuationResult,
    AllocationPlan,
    AppConfig,
    BatteryState,
    BootstrapRuntime,
    ControlEvent,
    InverterAllocation,
    InverterState,
    MarketSignal,
    ModuleHealth,
    ModuleRegistry,
    PolicyDecision,
    SiteSnapshot,
    SiteTotals,
    bootstrap_runtime,
    build_builtin_registry,
    event_to_dict,
    load_config,
)


class ModularContractsTest(unittest.TestCase):
    @unittest.skipUnless(find_spec("yaml") is not None, "PyYAML is not installed")
    def test_load_config_resolves_env_placeholders(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "config.yaml"
            path.write_text(
                """
site:
  name: Test Site
market:
  id: market-a
  type: amber
  api_key: ${TEST_AMBER_API_KEY}
  site_id: site-123
inverters:
  - id: inv-a
    type: goodwe_modbus
    host: 127.0.0.1
policy:
  id: policy-a
  type: site_export_cost_guard
allocator:
  id: alloc-a
  type: proportional_capacity
sinks:
  - id: sink-a
    type: json_event_file
""".strip(),
                encoding="utf-8",
            )

            try:
                import os

                os.environ["TEST_AMBER_API_KEY"] = "secret"
                config = load_config(path)
            finally:
                os.environ.pop("TEST_AMBER_API_KEY", None)

            self.assertIsInstance(config, AppConfig)
            self.assertEqual(config.market.id, "market-a")
            self.assertEqual(config.market.settings["api_key"], "secret")
    
    @unittest.skipUnless(find_spec("yaml") is not None, "PyYAML is not installed")
    def test_load_config_coerces_boolean_strings_for_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "config.yaml"
            path.write_text(
                """
site:
  name: Test Site
market:
  id: market-a
  type: amber
  enabled: ${TEST_MARKET_ENABLED}
  api_key: secret
  site_id: site-123
inverters:
  - id: inv-a
    type: goodwe_modbus
    host: 127.0.0.1
policy:
  id: policy-a
  type: site_export_cost_guard
allocator:
  id: alloc-a
  type: proportional_capacity
""".strip(),
                encoding="utf-8",
            )

            try:
                import os

                os.environ["TEST_MARKET_ENABLED"] = "false"
                with self.assertRaisesRegex(Exception, "must be enabled"):
                    load_config(path)
            finally:
                os.environ.pop("TEST_MARKET_ENABLED", None)

    @unittest.skipUnless(find_spec("yaml") is not None, "PyYAML is not installed")
    def test_bootstrap_runtime_instantiates_builtin_modules(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "config.yaml"
            path.write_text(
                """
site:
  name: Test Site
market:
  id: market-a
  type: amber
  api_key: ${TEST_AMBER_API_KEY}
  site_id: site-123
batteries:
  - id: battery-a
    type: alphaess_openapi
    app_id: ${TEST_ALPHA_APP_ID}
inverters:
  - id: inv-a
    type: goodwe_modbus
    host: 127.0.0.1
policy:
  id: policy-a
  type: site_export_cost_guard
allocator:
  id: alloc-a
  type: proportional_capacity
sinks:
  - id: sink-a
    type: json_event_file
""".strip(),
                encoding="utf-8",
            )

            try:
                import os

                os.environ["TEST_AMBER_API_KEY"] = "secret"
                os.environ["TEST_ALPHA_APP_ID"] = "alpha-id"
                config = load_config(path)
            finally:
                os.environ.pop("TEST_AMBER_API_KEY", None)
                os.environ.pop("TEST_ALPHA_APP_ID", None)

            runtime = bootstrap_runtime(config, build_builtin_registry())
            self.assertIsInstance(runtime, BootstrapRuntime)
            self.assertEqual(runtime.market.descriptor.module_id, "market-a")
            self.assertEqual(runtime.batteries[0].descriptor.module_type, "alphaess_openapi")
            self.assertEqual(runtime.inverters[0].descriptor.role, "inverter")
            self.assertEqual(runtime.metadata["site_name"], "Test Site")

    def test_registry_registers_by_role_and_type(self) -> None:
        registry = ModuleRegistry()

        def factory() -> str:
            return "ok"

        registry.register("market", "amber", factory)
        self.assertTrue(registry.has("market", "amber"))
        self.assertEqual(registry.get("market", "amber")(), "ok")

    def test_event_serialization_uses_generic_shapes(self) -> None:
        health = ModuleHealth(ok=True, age_s=5)
        event = ControlEvent(
            schema=2,
            event_id="evt-1",
            ts_utc=health.observed_at,
            host="host-a",
            loop=7,
            snapshot=SiteSnapshot(
                ts_utc=health.observed_at,
                market=MarketSignal(
                    module_id="market-a",
                    module_type="amber",
                    enabled=True,
                    health=health,
                    import_price_c_per_kwh=30.1,
                    export_price_c_per_kwh=-0.5,
                ),
                batteries=(
                    BatteryState(
                        module_id="battery-a",
                        module_type="alphaess_openapi",
                        enabled=True,
                        health=health,
                        soc_pct=97.0,
                        load_w=1200,
                        charge_w=400,
                    ),
                ),
                inverters=(
                    InverterState(
                        module_id="inverter-a",
                        module_type="goodwe_modbus",
                        enabled=True,
                        health=health,
                        rated_w=5000,
                        generation_w=2000,
                    ),
                ),
                totals=SiteTotals(load_w=1200, generation_w=2000, battery_charge_w=400),
            ),
            decision=PolicyDecision(
                policy_id="policy-a",
                target_site_generation_w=1600,
                export_allowed=False,
                reason="export_costly",
            ),
            allocation=AllocationPlan(
                allocator_id="alloc-a",
                total_target_w=1600,
                inverter_allocations=(
                    InverterAllocation(
                        module_id="inverter-a",
                        enabled=True,
                        target_w=1600,
                        target_pct=32,
                        reason="single_inverter",
                    ),
                ),
            ),
            actuation=(
                ActuationResult(
                    module_id="inverter-a",
                    command_type="inverter",
                    attempted=True,
                    success=True,
                ),
            ),
        )

        data = event_to_dict(event)
        self.assertEqual(data["schema"], 2)
        self.assertEqual(data["modules"]["market"]["market-a"]["module_id"], "market-a")
        self.assertEqual(data["modules"]["batteries"]["battery-a"]["state"]["charge_w"], 400)
        self.assertEqual(data["allocation"]["inverters"]["inverter-a"]["target_pct"], 32)
        self.assertEqual(data["site"]["totals"]["generation_w"], 2000)
        self.assertTrue(data["ts_utc"].endswith("Z"))
        self.assertEqual(
            event.ts_utc.tzinfo.utcoffset(event.ts_utc),
            timezone.utc.utcoffset(event.ts_utc),
        )


if __name__ == "__main__":
    unittest.main()
