from __future__ import annotations

import unittest
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from modular_control import (
    ActuationResult,
    AllocationPlan,
    BatteryCommand,
    BatteryState,
    InverterAllocation,
    InverterState,
    MarketSignal,
    ModularController,
    ModuleDescriptor,
    ModuleHealth,
    PolicyDecision,
    RuntimeState,
    SiteSnapshot,
    build_site_totals,
)


@dataclass
class FakeMarket:
    descriptor: ModuleDescriptor
    signal: MarketSignal | None

    def describe(self) -> ModuleDescriptor:
        return self.descriptor

    def poll(self, now: datetime) -> MarketSignal | None:
        return self.signal


@dataclass
class FakeBattery:
    descriptor: ModuleDescriptor
    state: BatteryState
    commands: list[BatteryCommand] = field(default_factory=list)

    def describe(self) -> ModuleDescriptor:
        return self.descriptor

    def poll(self, now: datetime) -> BatteryState:
        return self.state

    def apply_command(self, command: BatteryCommand) -> ActuationResult:
        self.commands.append(command)
        return ActuationResult(module_id=command.module_id, command_type="battery", attempted=True, success=True)


@dataclass
class FakeInverter:
    descriptor: ModuleDescriptor
    state: InverterState
    applied: list[tuple[bool, int, int | None]] = field(default_factory=list)

    def describe(self) -> ModuleDescriptor:
        return self.descriptor

    def poll(self, now: datetime) -> InverterState:
        return self.state

    def apply_command(self, command) -> ActuationResult:
        self.applied.append((command.enabled, command.target_w, command.target_pct))
        return ActuationResult(module_id=command.module_id, command_type="inverter", attempted=True, success=True)


@dataclass
class FakePolicy:
    descriptor: ModuleDescriptor

    def describe(self) -> ModuleDescriptor:
        return self.descriptor

    def decide(self, snapshot: SiteSnapshot, state: dict[str, Any]) -> PolicyDecision:
        state["called"] = True
        return PolicyDecision(
            policy_id=self.descriptor.module_id,
            target_site_generation_w=1500,
            export_allowed=False,
            reason=f"market={snapshot.market.module_id if snapshot.market else 'none'}",
            battery_commands=(BatteryCommand(module_id="battery-a", mode="hold"),),
        )


@dataclass
class FakeAllocator:
    descriptor: ModuleDescriptor

    def describe(self) -> ModuleDescriptor:
        return self.descriptor

    def allocate(self, snapshot: SiteSnapshot, decision: PolicyDecision, state: dict[str, Any]) -> AllocationPlan:
        state["target"] = decision.target_site_generation_w
        return AllocationPlan(
            allocator_id=self.descriptor.module_id,
            total_target_w=decision.target_site_generation_w,
            inverter_allocations=(
                InverterAllocation(
                    module_id="inverter-a",
                    enabled=True,
                    target_w=decision.target_site_generation_w,
                    target_pct=30,
                    reason="test-allocation",
                ),
            ),
        )


@dataclass
class FakeSink:
    descriptor: ModuleDescriptor
    events: list[Any] = field(default_factory=list)

    def describe(self) -> ModuleDescriptor:
        return self.descriptor

    def emit(self, event) -> None:
        self.events.append(event)


class ModularRuntimeTest(unittest.TestCase):
    def _health(self) -> ModuleHealth:
        return ModuleHealth(ok=True, age_s=1)

    def test_build_site_totals_aggregates_multiple_modules(self) -> None:
        totals = build_site_totals(
            batteries=(
                BatteryState(
                    module_id="battery-a",
                    module_type="alphaess_openapi",
                    enabled=True,
                    health=self._health(),
                    soc_pct=50.0,
                    charge_w=200,
                    discharge_w=0,
                    load_w=900,
                    grid_import_w=100,
                    grid_export_w=0,
                ),
                BatteryState(
                    module_id="battery-b",
                    module_type="alphaess_openapi",
                    enabled=True,
                    health=self._health(),
                    soc_pct=70.0,
                    charge_w=0,
                    discharge_w=150,
                    load_w=1000,
                    grid_import_w=0,
                    grid_export_w=50,
                ),
            ),
            inverters=(
                InverterState(
                    module_id="inverter-a",
                    module_type="goodwe_modbus",
                    enabled=True,
                    health=self._health(),
                    rated_w=5000,
                    generation_w=1800,
                ),
                InverterState(
                    module_id="inverter-b",
                    module_type="goodwe_modbus",
                    enabled=True,
                    health=self._health(),
                    rated_w=3000,
                    generation_w=700,
                ),
            ),
        )
        self.assertEqual(totals.load_w, 1900)
        self.assertEqual(totals.generation_w, 2500)
        self.assertEqual(totals.battery_charge_w, 200)
        self.assertEqual(totals.battery_discharge_w, 150)
        self.assertEqual(totals.grid_import_w, 100)
        self.assertEqual(totals.grid_export_w, 50)
        self.assertEqual(totals.battery_soc_pct, 60.0)

    def test_controller_run_cycle_executes_pipeline_and_emits_event(self) -> None:
        health = self._health()
        now = datetime.now(timezone.utc)
        market = FakeMarket(
            descriptor=ModuleDescriptor(role="market", module_id="market-a", module_type="amber", enabled=True),
            signal=MarketSignal(
                module_id="market-a",
                module_type="amber",
                enabled=True,
                health=health,
                import_price_c_per_kwh=30.0,
                export_price_c_per_kwh=5.0,
            ),
        )
        battery = FakeBattery(
            descriptor=ModuleDescriptor(role="battery", module_id="battery-a", module_type="alphaess_openapi", enabled=True),
            state=BatteryState(
                module_id="battery-a",
                module_type="alphaess_openapi",
                enabled=True,
                health=health,
                soc_pct=80.0,
                charge_w=200,
                load_w=1200,
            ),
        )
        inverter = FakeInverter(
            descriptor=ModuleDescriptor(role="inverter", module_id="inverter-a", module_type="goodwe_modbus", enabled=True),
            state=InverterState(
                module_id="inverter-a",
                module_type="goodwe_modbus",
                enabled=True,
                health=health,
                rated_w=5000,
                generation_w=1800,
            ),
        )
        policy = FakePolicy(
            descriptor=ModuleDescriptor(role="policy", module_id="policy-a", module_type="site_export_cost_guard", enabled=True)
        )
        allocator = FakeAllocator(
            descriptor=ModuleDescriptor(role="allocator", module_id="allocator-a", module_type="proportional_capacity", enabled=True)
        )
        sink = FakeSink(
            descriptor=ModuleDescriptor(role="sink", module_id="sink-a", module_type="json_event_file", enabled=True)
        )

        controller = ModularController(
            market=market,
            batteries=(battery,),
            inverters=(inverter,),
            policy=policy,
            allocator=allocator,
            sinks=(sink,),
            runtime_state=RuntimeState(host="test-host"),
        )

        event = controller.run_cycle(now)
        self.assertEqual(event.host, "test-host")
        self.assertEqual(event.loop, 1)
        self.assertEqual(event.snapshot.totals.load_w, 1200)
        self.assertEqual(event.snapshot.totals.generation_w, 1800)
        self.assertEqual(event.decision.target_site_generation_w, 1500)
        self.assertEqual(event.allocation.inverter_allocations[0].target_pct, 30)
        self.assertEqual(len(event.actuation), 2)
        self.assertEqual(battery.commands[0].mode, "hold")
        self.assertEqual(inverter.applied[0], (True, 1500, 30))
        self.assertEqual(len(sink.events), 1)


if __name__ == "__main__":
    unittest.main()
