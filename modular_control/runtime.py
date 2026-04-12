from __future__ import annotations

import socket
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .contracts import (
    ActuationResult,
    AllocationPlan,
    ControlEvent,
    InverterAllocation,
    ModuleRuntimeData,
    PolicyDecision,
    SiteSnapshot,
    SiteTotals,
)
from .events import CONTROL_EVENT_SCHEMA_VERSION
from .interfaces import (
    AllocatorModule,
    BatteryModule,
    InverterModule,
    MarketModule,
    PolicyModule,
    SinkModule,
)


@dataclass
class RuntimeState:
    loop: int = 0
    host: str = field(default_factory=socket.gethostname)
    policy_state: dict[str, Any] = field(default_factory=dict)
    allocator_state: dict[str, Any] = field(default_factory=dict)


def _sum_optional_int(values: list[int | None]) -> int | None:
    present = [int(v) for v in values if v is not None]
    if not present:
        return None
    return sum(present)


def _average_optional_float(values: list[float | None]) -> float | None:
    present = [float(v) for v in values if v is not None]
    if not present:
        return None
    return sum(present) / float(len(present))


def build_site_totals(snapshot: SiteSnapshot | None = None, *, batteries=(), inverters=()) -> SiteTotals:
    battery_items = tuple(snapshot.batteries if snapshot is not None else batteries)
    inverter_items = tuple(snapshot.inverters if snapshot is not None else inverters)
    return SiteTotals(
        load_w=_sum_optional_int([item.load_w for item in battery_items]),
        generation_w=_sum_optional_int([item.generation_w for item in inverter_items]),
        battery_charge_w=_sum_optional_int([item.charge_w for item in battery_items]),
        battery_discharge_w=_sum_optional_int([item.discharge_w for item in battery_items]),
        grid_import_w=_sum_optional_int([item.grid_import_w for item in battery_items]),
        grid_export_w=_sum_optional_int([item.grid_export_w for item in battery_items]),
        battery_soc_pct=_average_optional_float([item.soc_pct for item in battery_items]),
    )


def _module_runtime_data_from_snapshot(snapshot: SiteSnapshot) -> tuple[ModuleRuntimeData, ...]:
    modules = list(snapshot.modules)
    market = snapshot.market
    if market is not None:
        modules.append(
            ModuleRuntimeData(
                role="market",
                module_id=market.module_id,
                module_type=market.module_type,
                enabled=market.enabled,
                health=market.health,
                metrics=dict(market.metrics),
                raw=market.raw,
            )
        )
    for battery in snapshot.batteries:
        modules.append(
            ModuleRuntimeData(
                role="battery",
                module_id=battery.module_id,
                module_type=battery.module_type,
                enabled=battery.enabled,
                health=battery.health,
                metrics=dict(battery.metrics),
                raw=battery.raw,
            )
        )
    for inverter in snapshot.inverters:
        modules.append(
            ModuleRuntimeData(
                role="inverter",
                module_id=inverter.module_id,
                module_type=inverter.module_type,
                enabled=inverter.enabled,
                health=inverter.health,
                metrics=dict(inverter.metrics),
                raw=inverter.raw,
            )
        )
    return tuple(modules)


class ModularController:
    def __init__(
        self,
        *,
        market: MarketModule | None,
        batteries: tuple[BatteryModule, ...],
        inverters: tuple[InverterModule, ...],
        policy: PolicyModule,
        allocator: AllocatorModule,
        sinks: tuple[SinkModule, ...] = (),
        runtime_state: RuntimeState | None = None,
    ) -> None:
        self.market = market
        self.batteries = tuple(batteries)
        self.inverters = tuple(inverters)
        self.policy = policy
        self.allocator = allocator
        self.sinks = tuple(sinks)
        self.runtime_state = runtime_state or RuntimeState()

    def poll_snapshot(self, now: datetime) -> SiteSnapshot:
        market_signal = None
        if self.market is not None and self.market.descriptor.enabled:
            market_signal = self.market.poll(now)

        batteries = tuple(
            module.poll(now) for module in self.batteries if module.descriptor.enabled
        )
        inverters = tuple(
            module.poll(now) for module in self.inverters if module.descriptor.enabled
        )
        snapshot = SiteSnapshot(
            ts_utc=now,
            market=market_signal,
            batteries=batteries,
            inverters=inverters,
            totals=build_site_totals(batteries=batteries, inverters=inverters),
        )
        return SiteSnapshot(
            ts_utc=snapshot.ts_utc,
            market=snapshot.market,
            batteries=snapshot.batteries,
            inverters=snapshot.inverters,
            totals=snapshot.totals,
            modules=_module_runtime_data_from_snapshot(snapshot),
        )

    def _apply_battery_commands(self, decision: PolicyDecision) -> list[ActuationResult]:
        results: list[ActuationResult] = []
        battery_map = {module.descriptor.module_id: module for module in self.batteries if module.descriptor.enabled}
        for command in decision.battery_commands:
            module = battery_map.get(command.module_id)
            if module is None:
                results.append(
                    ActuationResult(
                        module_id=command.module_id,
                        command_type="battery",
                        attempted=False,
                        success=False,
                        error="battery_module_not_found",
                    )
                )
                continue
            results.append(module.apply_command(command))
        return results

    def _apply_inverter_allocations(self, allocation: AllocationPlan) -> list[ActuationResult]:
        results: list[ActuationResult] = []
        inverter_map = {module.descriptor.module_id: module for module in self.inverters if module.descriptor.enabled}
        for item in allocation.inverter_allocations:
            module = inverter_map.get(item.module_id)
            if module is None:
                results.append(
                    ActuationResult(
                        module_id=item.module_id,
                        command_type="inverter",
                        attempted=False,
                        success=False,
                        error="inverter_module_not_found",
                    )
                )
                continue
            results.append(
                module.apply_command(
                    command=self._allocation_to_command(item),
                )
            )
        return results

    @staticmethod
    def _allocation_to_command(item: InverterAllocation):
        from .contracts import InverterCommand

        return InverterCommand(
            module_id=item.module_id,
            enabled=item.enabled,
            target_w=item.target_w,
            target_pct=item.target_pct,
            metadata=dict(item.metadata),
        )

    def run_cycle(self, now: datetime) -> ControlEvent:
        self.runtime_state.loop += 1
        snapshot = self.poll_snapshot(now)
        decision = self.policy.decide(snapshot, self.runtime_state.policy_state)
        allocation = self.allocator.allocate(snapshot, decision, self.runtime_state.allocator_state)
        actuation = tuple(self._apply_battery_commands(decision) + self._apply_inverter_allocations(allocation))
        event = ControlEvent(
            schema=CONTROL_EVENT_SCHEMA_VERSION,
            event_id=str(uuid.uuid4()),
            ts_utc=now,
            host=self.runtime_state.host,
            loop=self.runtime_state.loop,
            snapshot=snapshot,
            decision=decision,
            allocation=allocation,
            actuation=actuation,
        )
        for sink in self.sinks:
            if sink.descriptor.enabled:
                sink.emit(event)
        return event
