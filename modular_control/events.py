from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from typing import Any

from .contracts import ActuationResult, AllocationPlan, BatteryState, ControlEvent, InverterState, MarketSignal, PolicyDecision


CONTROL_EVENT_SCHEMA_VERSION = 2


def _normalize(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if is_dataclass(value):
        return _normalize(asdict(value))
    if isinstance(value, dict):
        return {str(key): _normalize(val) for key, val in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    return value


def _health_to_dict(health: Any) -> dict[str, Any]:
    return {
        "ok": bool(health.ok),
        "stale": bool(health.stale),
        "message": health.message,
        "age_s": health.age_s,
        "observed_at": _normalize(health.observed_at),
    }


def _market_to_dict(market: MarketSignal) -> dict[str, Any]:
    return {
        "module_id": market.module_id,
        "module_type": market.module_type,
        "enabled": market.enabled,
        "health": _health_to_dict(market.health),
        "prices": {
            "import_c_per_kwh": market.import_price_c_per_kwh,
            "export_c_per_kwh": market.export_price_c_per_kwh,
            "interval_end_utc": _normalize(market.interval_end_utc),
            "resolution_min": market.resolution_min,
            # Customer sign. Events written before this have provider feed-in.
            "price_sign": "customer",
        },
        "metrics": _normalize(market.metrics),
        "raw": _normalize(market.raw),
    }


def _battery_to_dict(battery: BatteryState) -> dict[str, Any]:
    return {
        "module_id": battery.module_id,
        "module_type": battery.module_type,
        "enabled": battery.enabled,
        "health": _health_to_dict(battery.health),
        "capabilities": _normalize(battery.capabilities),
        "telemetry": _normalize(battery.telemetry),
        "state": {
            "soc_pct": battery.soc_pct,
            "power_w": battery.power_w,
            "charge_w": battery.charge_w,
            "discharge_w": battery.discharge_w,
            "load_w": battery.load_w,
            "grid_import_w": battery.grid_import_w,
            "grid_export_w": battery.grid_export_w,
            "mode": battery.state,
            "supports_commands": battery.supports_commands,
        },
        "metrics": _normalize(battery.metrics),
        "raw": _normalize(battery.raw),
    }


def _inverter_to_dict(inverter: InverterState) -> dict[str, Any]:
    return {
        "module_id": inverter.module_id,
        "module_type": inverter.module_type,
        "enabled": inverter.enabled,
        "health": _health_to_dict(inverter.health),
        "capabilities": _normalize(inverter.capabilities),
        "telemetry": _normalize(inverter.telemetry),
        "state": {
            "rated_w": inverter.rated_w,
            "generation_w": inverter.generation_w,
            "feed_w": inverter.feed_w,
            "current_limit_pct": inverter.current_limit_pct,
            "current_limit_enabled": inverter.current_limit_enabled,
            "available_w": inverter.available_w,
            "priority": inverter.priority,
        },
        "metrics": _normalize(inverter.metrics),
        "raw": _normalize(inverter.raw),
    }


def _decision_to_dict(decision: PolicyDecision) -> dict[str, Any]:
    return {
        "policy_id": decision.policy_id,
        "target_site_generation_w": decision.target_site_generation_w,
        "export_allowed": decision.export_allowed,
        "export_price_threshold_c_per_kwh": decision.export_price_threshold_c_per_kwh,
        "reason": decision.reason,
        "battery_commands": _normalize(decision.battery_commands),
        "metadata": _normalize(decision.metadata),
    }


def _allocation_to_dict(allocation: AllocationPlan) -> dict[str, Any]:
    return {
        "allocator_id": allocation.allocator_id,
        "total_target_w": allocation.total_target_w,
        "unallocated_w": allocation.unallocated_w,
        "inverters": {
            item.module_id: {
                "enabled": item.enabled,
                "target_w": item.target_w,
                "target_pct": item.target_pct,
                "reason": item.reason,
                "metadata": _normalize(item.metadata),
            }
            for item in allocation.inverter_allocations
        },
        "metadata": _normalize(allocation.metadata),
    }


def _actuation_to_dict(actuation: tuple[ActuationResult, ...]) -> dict[str, Any]:
    return {
        "results": [
            {
                "module_id": item.module_id,
                "command_type": item.command_type,
                "attempted": item.attempted,
                "success": item.success,
                "error": item.error,
                "observed_state": _normalize(item.observed_state),
            }
            for item in actuation
        ]
    }


def event_to_dict(event: ControlEvent) -> dict[str, Any]:
    if int(event.schema) != CONTROL_EVENT_SCHEMA_VERSION:
        raise ValueError(
            f"ControlEvent schema version mismatch: got {event.schema}, expected {CONTROL_EVENT_SCHEMA_VERSION}"
        )
    snapshot = event.snapshot
    return {
        "schema": CONTROL_EVENT_SCHEMA_VERSION,
        "event_id": event.event_id,
        "ts_utc": _normalize(event.ts_utc),
        "ts_epoch_ms": int(event.ts_utc.timestamp() * 1000.0),
        "host": event.host,
        "loop": event.loop,
        "site": {
            "ts_utc": _normalize(snapshot.ts_utc),
            "totals": _normalize(snapshot.totals),
        },
        "modules": {
            "market": {} if snapshot.market is None else {snapshot.market.module_id: _market_to_dict(snapshot.market)},
            "batteries": {item.module_id: _battery_to_dict(item) for item in snapshot.batteries},
            "inverters": {item.module_id: _inverter_to_dict(item) for item in snapshot.inverters},
        },
        "decision": _decision_to_dict(event.decision),
        "allocation": _allocation_to_dict(event.allocation),
        "actuation": _actuation_to_dict(event.actuation),
    }
