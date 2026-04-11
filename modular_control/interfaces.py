from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from .config import ModuleConfig
from .contracts import (
    ActuationResult,
    AllocationPlan,
    BatteryCommand,
    BatteryState,
    ControlEvent,
    InverterCommand,
    InverterState,
    MarketSignal,
    PolicyDecision,
    SiteSnapshot,
)


@dataclass(frozen=True)
class ModuleDescriptor:
    role: str
    module_id: str
    module_type: str
    enabled: bool
    settings: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class RuntimeModule(Protocol):
    descriptor: ModuleDescriptor

    def describe(self) -> ModuleDescriptor:
        ...


@runtime_checkable
class MarketModule(RuntimeModule, Protocol):
    def poll(self, now: datetime) -> MarketSignal | None:
        ...


@runtime_checkable
class BatteryModule(RuntimeModule, Protocol):
    def poll(self, now: datetime) -> BatteryState:
        ...

    def apply_command(self, command: BatteryCommand) -> ActuationResult:
        ...


@runtime_checkable
class InverterModule(RuntimeModule, Protocol):
    def poll(self, now: datetime) -> InverterState:
        ...

    def apply_command(self, command: InverterCommand) -> ActuationResult:
        ...


@runtime_checkable
class PolicyModule(RuntimeModule, Protocol):
    def decide(self, snapshot: SiteSnapshot, state: dict[str, Any]) -> PolicyDecision:
        ...


@runtime_checkable
class AllocatorModule(RuntimeModule, Protocol):
    def allocate(self, snapshot: SiteSnapshot, decision: PolicyDecision, state: dict[str, Any]) -> AllocationPlan:
        ...


@runtime_checkable
class SinkModule(RuntimeModule, Protocol):
    def emit(self, event: ControlEvent) -> None:
        ...


@dataclass(frozen=True)
class BootstrapModule:
    descriptor: ModuleDescriptor

    @classmethod
    def from_config(cls, role: str, config: ModuleConfig) -> "BootstrapModule":
        return cls(
            descriptor=ModuleDescriptor(
                role=role,
                module_id=config.id,
                module_type=config.type,
                enabled=config.enabled,
                settings=dict(config.settings),
            )
        )

    def describe(self) -> ModuleDescriptor:
        return self.descriptor
