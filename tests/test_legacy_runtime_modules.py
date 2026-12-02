from __future__ import annotations

import tempfile
import unittest
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from modular_control import (
    AlphaEssBatteryModule,
    AlphaEssSmile5BatteryModule,
    AmberMarketModule,
    GoodWeInverterModule,
    build_runtime_controller,
    load_config,
)
from modular_control.config import ModuleConfig
from modular_control.interfaces import ModuleDescriptor
from modular_control.registry import ModuleRegistry


class FakeAmberClient:
    def __init__(self):
        self.fail = False

    def get_current_prices(self, resolution_min: int = 5):
        if self.fail:
            raise RuntimeError("amber offline")
        return 31.2, -0.8, None, datetime.now(timezone.utc), [{"perKwh": 31.2}]

    def get_usage(self, start_date: str, end_date: str, resolution_min: int = 5):
        return []


class FakeAlphaClient:
    def __init__(self):
        self.fail = False
        self.fail_list = False
        self.last_power_calls = 0

    def get_ess_list(self):
        if self.fail_list:
            raise RuntimeError("alpha list offline")
        return [{"sysSn": "SYS123"}]

    def get_last_power_data(self, sys_sn: str):
        self.last_power_calls += 1
        if self.fail:
            raise RuntimeError("alpha offline")
        return {
            "pLoad": 1100,
            "pBat": 250,
            "pGrid": -120,
            "soc": 76.5,
            "pPv": 1800,
            "pEv": 0,
        }


class FakeRuntime:
    def __init__(self):
        self.gen_power_w = 2200
        self.pv_power_est_w = 2400
        self.feed_power_w = -150
        self.power_limit_fn = 1
        self.meter_ok = 1
        self.wifi = 88
        self.inverter_temp_c = 41.2
        self.raw = {"profile": "dt"}


class FakeReader:
    def read(self):
        return FakeRuntime()


class FakeLimiter:
    rated_w = 5000
    mode = "active_pct"

    def __init__(self):
        self.last = None

    def read_current(self):
        return {"enabled": 1, "pct": 55, "pct10": 550}

    def set_limit_pct(self, enabled: bool, pct: int):
        self.last = (enabled, pct)


class FakeModbus:
    def __init__(self):
        self.client = object()

    def connect(self):
        self.client = object()
        return True


class FakeModbusTransport:
    def __init__(self, registers=None, fail: bool = False):
        self.registers = dict(registers or {})
        self.fail = fail

    def read_holding_registers(self, address: int, count: int):
        if self.fail:
            raise RuntimeError("modbus offline")
        return [int(self.registers.get(address + idx, 0)) for idx in range(count)]

    def read_register(self, address: int):
        return int(self.read_holding_registers(address, 1)[0])


@dataclass
class StubModule:
    descriptor: ModuleDescriptor

    def describe(self):
        return self.descriptor


class StubMarket(StubModule):
    def poll(self, now):
        return None


class StubBattery(StubModule):
    def poll(self, now):
        raise NotImplementedError

    def apply_command(self, command):
        raise NotImplementedError


class StubInverter(StubModule):
    def poll(self, now):
        raise NotImplementedError

    def apply_command(self, command):
        raise NotImplementedError


class StubPolicy(StubModule):
    def decide(self, snapshot, state):
        raise NotImplementedError


class StubAllocator(StubModule):
    def allocate(self, snapshot, decision, state):
        raise NotImplementedError


class StubSink(StubModule):
    def emit(self, event):
        raise NotImplementedError


class LegacyRuntimeModulesTest(unittest.TestCase):
    def test_amber_market_module_normalizes_current_prices(self) -> None:
        client = FakeAmberClient()
        module = AmberMarketModule(
            descriptor=ModuleDescriptor(role="market", module_id="amber-a", module_type="amber", enabled=True),
            client=client,
            max_stale_sec=900,
            resolution_min=5,
            fetch_usage=False,
            usage_resolution_min=5,
        )

        signal = module.poll(datetime.now(timezone.utc))
        self.assertEqual(signal.module_id, "amber-a")
        self.assertEqual(signal.import_price_c_per_kwh, 31.2)
        self.assertEqual(signal.export_price_c_per_kwh, -0.8)
        self.assertTrue(signal.health.ok)
        self.assertEqual(signal.metrics["state"], "ok")

        client.fail = True
        cached = module.poll(signal.health.observed_at + timedelta(seconds=30))
        self.assertTrue(cached.health.ok)
        self.assertFalse(cached.health.stale)
        self.assertEqual(cached.health.age_s, 30)

        stale = module.poll(signal.health.observed_at + timedelta(seconds=901))
        self.assertFalse(stale.health.ok)
        self.assertTrue(stale.health.stale)
        self.assertEqual(stale.health.age_s, 901)

    def test_alpha_battery_module_normalizes_signs(self) -> None:
        client = FakeAlphaClient()
        config = ModuleConfig(
            id="alpha-a",
            type="alphaess_openapi",
            settings={
                "app_id": "id",
                "app_secret": "secret",
                "sys_sn": "1",
                "sign_convention": {
                    "pbat_positive_is_charge": True,
                    "pgrid_positive_is_import": False,
                },
            },
        )
        module = AlphaEssBatteryModule(
            ModuleDescriptor(role="battery", module_id="alpha-a", module_type="alphaess_openapi", enabled=True),
            config,
            client=client,
        )
        state = module.poll(datetime.now(timezone.utc))
        self.assertEqual(state.load_w, 1100)
        self.assertEqual(state.charge_w, 250)
        self.assertEqual(state.grid_import_w, 120)
        self.assertEqual(state.grid_export_w, 0)
        self.assertEqual(state.state, "charging")

        client.fail = True
        cached = module.poll(state.health.observed_at + timedelta(seconds=5))
        self.assertTrue(cached.health.ok)
        self.assertFalse(cached.health.stale)
        self.assertEqual(cached.health.age_s, 5)

        stale = module.poll(state.health.observed_at + timedelta(seconds=31))
        self.assertFalse(stale.health.ok)
        self.assertTrue(stale.health.stale)
        self.assertEqual(stale.health.age_s, 31)

    def test_alpha_battery_module_does_not_crash_init_when_site_list_times_out(self) -> None:
        client = FakeAlphaClient()
        client.fail_list = True
        config = ModuleConfig(
            id="alpha-a",
            type="alphaess_openapi",
            settings={
                "app_id": "id",
                "app_secret": "secret",
                "sys_sn": "1",
            },
        )
        module = AlphaEssBatteryModule(
            ModuleDescriptor(role="battery", module_id="alpha-a", module_type="alphaess_openapi", enabled=True),
            config,
            client=client,
        )
        state = module.poll(datetime.now(timezone.utc))
        self.assertFalse(state.health.ok)
        self.assertTrue(state.health.stale)
        self.assertIn("offline", str(state.health.message))

    def test_alpha_battery_module_logs_failure_and_recovery(self) -> None:
        client = FakeAlphaClient()
        client.fail = True
        config = ModuleConfig(
            id="alpha-a",
            type="alphaess_openapi",
            settings={
                "app_id": "id",
                "app_secret": "secret",
                "sys_sn": "SYS123",
                "min_poll_interval_sec": 0,
            },
        )
        module = AlphaEssBatteryModule(
            ModuleDescriptor(role="battery", module_id="alpha-a", module_type="alphaess_openapi", enabled=True),
            config,
            client=client,
        )
        first_now = datetime.now(timezone.utc)
        with self.assertLogs("modular_control.adapters", level="WARNING") as captured:
            module.poll(first_now)
        self.assertTrue(any("poll failed" in line and "retry_in=" in line for line in captured.output))

        client.fail = False
        with self.assertLogs("modular_control.adapters", level="INFO") as captured:
            module.poll(first_now + timedelta(seconds=2))
        self.assertTrue(any("recovered" in line and "after_failures=" in line for line in captured.output))

    def test_alpha_battery_module_uses_backoff_after_failure(self) -> None:
        client = FakeAlphaClient()
        client.fail = True
        config = ModuleConfig(
            id="alpha-a",
            type="alphaess_openapi",
            settings={
                "app_id": "id",
                "app_secret": "secret",
                "sys_sn": "SYS123",
                "min_poll_interval_sec": 0,
                "failure_backoff_min_sec": 30,
                "failure_backoff_max_sec": 120,
            },
        )
        module = AlphaEssBatteryModule(
            ModuleDescriptor(role="battery", module_id="alpha-a", module_type="alphaess_openapi", enabled=True),
            config,
            client=client,
        )
        first_now = datetime.now(timezone.utc)
        module.poll(first_now)
        self.assertEqual(client.last_power_calls, 1)
        module.poll(first_now + timedelta(seconds=10))
        self.assertEqual(client.last_power_calls, 1)
        module.poll(first_now + timedelta(seconds=31))
        self.assertEqual(client.last_power_calls, 2)

    def test_goodwe_inverter_module_reads_and_applies_limit(self) -> None:
        config = ModuleConfig(
            id="gw-a",
            type="goodwe_modbus",
            settings={"host": "127.0.0.1", "unit": 247, "rated_w": 5000, "priority": 75},
        )
        limiter = FakeLimiter()
        module = GoodWeInverterModule(
            ModuleDescriptor(role="inverter", module_id="gw-a", module_type="goodwe_modbus", enabled=True),
            config,
            modbus=FakeModbus(),
            limiter=limiter,
            reader=FakeReader(),
        )

        state = module.poll(datetime.now(timezone.utc))
        self.assertEqual(state.generation_w, 2200)
        self.assertEqual(state.current_limit_pct, 55)
        self.assertEqual(state.priority, 75)

        from modular_control.contracts import InverterCommand

        result = module.apply_command(InverterCommand(module_id="gw-a", enabled=True, target_w=1500, target_pct=30))
        self.assertTrue(result.success)
        self.assertEqual(limiter.last, (True, 30))

    def test_alphaess_smile5_modbus_module_normalizes_telemetry(self) -> None:
        config = ModuleConfig(
            id="smile-a",
            type="alphaess_smile5_modbus",
            settings={
                "max_stale_sec": 30,
                "transport": {"type": "tcp", "host": "127.0.0.1", "unit": 1},
            },
        )
        transport = FakeModbusTransport(
            registers={
                33: 0,
                34: 120,
                256: 512,
                257: 65531,
                258: 805,
                281: 102,
                294: 65336,
                1036: 0,
                1037: 2100,
            }
        )
        module = AlphaEssSmile5BatteryModule(
            ModuleDescriptor(role="battery", module_id="smile-a", module_type="alphaess_smile5_modbus", enabled=True),
            config,
            transport=transport,
        )
        state = module.poll(datetime.now(timezone.utc))
        self.assertEqual(state.soc_pct, 80.5)
        self.assertEqual(state.load_w, 2020)
        self.assertEqual(state.charge_w, 200)
        self.assertEqual(state.grid_import_w, 120)
        self.assertEqual(state.capacity_wh, 10200)
        self.assertEqual(state.capabilities.transport, "tcp")
        self.assertTrue(state.telemetry["provides_site_grid"])

    def test_alphaess_smile5_modbus_module_returns_stale_state_after_failure(self) -> None:
        config = ModuleConfig(
            id="smile-a",
            type="alphaess_smile5_modbus",
            settings={
                "max_stale_sec": 30,
                "transport": {"type": "serial", "serial_port": "/dev/ttyUSB0", "unit": 1},
            },
        )
        module = AlphaEssSmile5BatteryModule(
            ModuleDescriptor(role="battery", module_id="smile-a", module_type="alphaess_smile5_modbus", enabled=True),
            config,
            transport=FakeModbusTransport(fail=True),
        )
        state = module.poll(datetime.now(timezone.utc))
        self.assertFalse(state.health.ok)
        self.assertTrue(state.health.stale)
        self.assertEqual(state.capabilities.transport, "serial")

    def test_runtime_controller_can_be_built_from_runtime_registry(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "config.yaml"
            path.write_text(
                """
site:
  name: Test Site
market:
  id: market-a
  type: amber
  api_key: test
  site_id: site
batteries:
  - id: battery-a
    type: alphaess_openapi
    app_id: alpha
    app_secret: secret
    sys_sn: SYS123
inverters:
  - id: inverter-a
    type: goodwe_modbus
    host: 127.0.0.1
policy:
  id: policy-a
  type: site_export_cost_guard
allocator:
  id: allocator-a
  type: proportional_capacity
sinks:
  - id: sink-a
    type: json_event_file
    event_dir: export/test-events
""".strip(),
                encoding="utf-8",
            )
            config = load_config(path)
            registry = ModuleRegistry()
            registry.register("market", "amber", lambda module_config: StubMarket(ModuleDescriptor("market", module_config.id, module_config.type, True)))
            registry.register("battery", "alphaess_openapi", lambda module_config: StubBattery(ModuleDescriptor("battery", module_config.id, module_config.type, True)))
            registry.register("inverter", "goodwe_modbus", lambda module_config: StubInverter(ModuleDescriptor("inverter", module_config.id, module_config.type, True)))
            registry.register("policy", "site_export_cost_guard", lambda module_config: StubPolicy(ModuleDescriptor("policy", module_config.id, module_config.type, True)))
            registry.register("allocator", "proportional_capacity", lambda module_config: StubAllocator(ModuleDescriptor("allocator", module_config.id, module_config.type, True)))
            registry.register("sink", "json_event_file", lambda module_config: StubSink(ModuleDescriptor("sink", module_config.id, module_config.type, True)))
            controller = build_runtime_controller(config, registry=registry)
            self.assertEqual(controller.market.descriptor.module_id, "market-a")
            self.assertEqual(controller.batteries[0].descriptor.module_id, "battery-a")
            self.assertEqual(controller.inverters[0].descriptor.module_id, "inverter-a")

    def test_runtime_controller_supports_alphaess_smile5_modbus_type(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "config.yaml"
            path.write_text(
                """
site:
  name: Test Site
market:
  id: market-a
  type: amber
  api_key: test
  site_id: site
batteries:
  - id: battery-a
    type: alphaess_smile5_modbus
    transport:
      type: tcp
      host: 127.0.0.1
      unit: 1
    register_map:
      base_register: 0
      count: 6
inverters:
  - id: inverter-a
    type: goodwe_modbus
    host: 127.0.0.1
policy:
  id: policy-a
  type: site_export_cost_guard
allocator:
  id: allocator-a
  type: proportional_capacity
""".strip(),
                encoding="utf-8",
            )
            config = load_config(path)
            registry = ModuleRegistry()
            registry.register("market", "amber", lambda module_config: StubMarket(ModuleDescriptor("market", module_config.id, module_config.type, True)))
            registry.register("battery", "alphaess_smile5_modbus", lambda module_config: StubBattery(ModuleDescriptor("battery", module_config.id, module_config.type, True)))
            registry.register("inverter", "goodwe_modbus", lambda module_config: StubInverter(ModuleDescriptor("inverter", module_config.id, module_config.type, True)))
            registry.register("policy", "site_export_cost_guard", lambda module_config: StubPolicy(ModuleDescriptor("policy", module_config.id, module_config.type, True)))
            registry.register("allocator", "proportional_capacity", lambda module_config: StubAllocator(ModuleDescriptor("allocator", module_config.id, module_config.type, True)))
            controller = build_runtime_controller(config, registry=registry)
            self.assertEqual(controller.batteries[0].descriptor.module_type, "alphaess_smile5_modbus")


if __name__ == "__main__":
    unittest.main()
