from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal, Optional


ModuleRole = Literal["market", "battery", "inverter", "policy", "allocator", "sink"]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class ModuleHealth:
    ok: bool
    stale: bool = False
    message: Optional[str] = None
    age_s: Optional[int] = None
    observed_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True)
class ModuleRuntimeData:
    role: ModuleRole
    module_id: str
    module_type: str
    enabled: bool
    health: ModuleHealth
    metrics: dict[str, Any] = field(default_factory=dict)
    raw: Optional[dict[str, Any]] = None


@dataclass(frozen=True)
class ModuleCapabilities:
    telemetry: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    transport: Optional[str] = None


@dataclass(frozen=True)
class MarketSignal:
    module_id: str
    module_type: str
    enabled: bool
    health: ModuleHealth
    import_price_c_per_kwh: Optional[float]
    export_price_c_per_kwh: Optional[float]
    interval_end_utc: Optional[datetime] = None
    resolution_min: Optional[int] = None
    metrics: dict[str, Any] = field(default_factory=dict)
    raw: Optional[dict[str, Any]] = None


@dataclass(frozen=True)
class BatteryState:
    module_id: str
    module_type: str
    enabled: bool
    health: ModuleHealth
    capacity_wh: Optional[int] = None
    soc_pct: Optional[float] = None
    power_w: Optional[int] = None
    charge_w: Optional[int] = None
    discharge_w: Optional[int] = None
    load_w: Optional[int] = None
    grid_import_w: Optional[int] = None
    grid_export_w: Optional[int] = None
    state: Optional[str] = None
    supports_commands: bool = False
    capabilities: ModuleCapabilities = field(default_factory=ModuleCapabilities)
    telemetry: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    raw: Optional[dict[str, Any]] = None


@dataclass(frozen=True)
class InverterState:
    module_id: str
    module_type: str
    enabled: bool
    health: ModuleHealth
    rated_w: int
    generation_w: Optional[int] = None
    feed_w: Optional[int] = None
    current_limit_pct: Optional[int] = None
    current_limit_enabled: Optional[bool] = None
    available_w: Optional[int] = None
    priority: int = 100
    capabilities: ModuleCapabilities = field(default_factory=ModuleCapabilities)
    telemetry: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    raw: Optional[dict[str, Any]] = None


@dataclass(frozen=True)
class SiteTotals:
    load_w: Optional[int] = None
    generation_w: Optional[int] = None
    battery_charge_w: Optional[int] = None
    battery_discharge_w: Optional[int] = None
    grid_import_w: Optional[int] = None
    grid_export_w: Optional[int] = None
    battery_soc_pct: Optional[float] = None


@dataclass(frozen=True)
class SiteSnapshot:
    ts_utc: datetime
    market: Optional[MarketSignal]
    batteries: tuple[BatteryState, ...]
    inverters: tuple[InverterState, ...]
    totals: SiteTotals
    modules: tuple[ModuleRuntimeData, ...] = ()


@dataclass(frozen=True)
class BatteryCommand:
    module_id: str
    mode: str
    target_w: Optional[int] = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class InverterCommand:
    module_id: str
    enabled: bool
    target_w: int
    target_pct: Optional[int] = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PolicyDecision:
    policy_id: str
    target_site_generation_w: int
    export_allowed: bool
    export_price_threshold_c_per_kwh: Optional[float] = None
    reason: str = ""
    battery_commands: tuple[BatteryCommand, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class InverterAllocation:
    module_id: str
    enabled: bool
    target_w: int
    target_pct: Optional[int] = None
    reason: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AllocationPlan:
    allocator_id: str
    total_target_w: int
    inverter_allocations: tuple[InverterAllocation, ...]
    unallocated_w: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ActuationResult:
    module_id: str
    command_type: Literal["inverter", "battery"]
    attempted: bool
    success: bool
    error: Optional[str] = None
    observed_state: Optional[dict[str, Any]] = None


@dataclass(frozen=True)
class ControlEvent:
    schema: int
    event_id: str
    ts_utc: datetime
    host: str
    loop: int
    snapshot: SiteSnapshot
    decision: PolicyDecision
    allocation: AllocationPlan
    actuation: tuple[ActuationResult, ...]
