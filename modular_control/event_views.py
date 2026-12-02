from __future__ import annotations

from typing import Any


def _sum_optional_number(values: list[Any]) -> int | None:
    present = [int(v) for v in values if v is not None]
    if not present:
        return None
    return sum(present)


def _avg_optional_number(values: list[Any]) -> float | None:
    present = [float(v) for v in values if v is not None]
    if not present:
        return None
    return sum(present) / float(len(present))


def _customer_feedin_c(prices: dict[str, Any]) -> Any:
    """Return feed-in in customer cents: positive pays the customer.

    New events are already converted and marked price_sign=customer.
    Older events stored Amber's provider feed-in, which is the opposite sign.
    """
    value = prices.get("export_c_per_kwh")
    if value is None or prices.get("price_sign") == "customer":
        return value
    try:
        return -float(value)
    except (TypeError, ValueError):
        return value


def _max_optional_number(values: list[Any]) -> float | None:
    present = [float(v) for v in values if v is not None]
    if not present:
        return None
    return max(present)


def _min_optional_number(values: list[Any]) -> int | None:
    present = [int(v) for v in values if v is not None]
    if not present:
        return None
    return min(present)


def _collect_group_items(modules: dict[str, Any], group_name: str) -> list[dict[str, Any]]:
    group = modules.get(group_name) or {}
    if not isinstance(group, dict):
        return []
    return [item for item in group.values() if isinstance(item, dict)]


def legacy_sources_from_event(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    if isinstance(data.get("sources"), dict):
        return dict(data.get("sources") or {})
    if "modules" not in data:
        return {}

    modules = data.get("modules") or {}
    if not isinstance(modules, dict):
        return {}

    market_items = _collect_group_items(modules, "market")
    battery_items = _collect_group_items(modules, "batteries")
    inverter_items = _collect_group_items(modules, "inverters")

    market = market_items[0] if market_items else {}
    market_prices = market.get("prices") if isinstance(market.get("prices"), dict) else {}
    market_health = market.get("health") if isinstance(market.get("health"), dict) else {}
    market_metrics = market.get("metrics") if isinstance(market.get("metrics"), dict) else {}

    battery_states = [item.get("state") for item in battery_items if isinstance(item.get("state"), dict)]
    battery_healths = [item.get("health") for item in battery_items if isinstance(item.get("health"), dict)]
    battery_metrics_list = [item.get("metrics") for item in battery_items if isinstance(item.get("metrics"), dict)]
    battery_telemetry_list = [item.get("telemetry") for item in battery_items if isinstance(item.get("telemetry"), dict)]
    battery_modes = sorted({str(state.get("mode")) for state in battery_states if state.get("mode")})
    if not battery_modes:
        battery_mode = None
    elif len(battery_modes) == 1:
        battery_mode = battery_modes[0]
    else:
        battery_mode = "mixed"

    inverter_states = [item.get("state") for item in inverter_items if isinstance(item.get("state"), dict)]
    inverter_metrics_list = [item.get("metrics") for item in inverter_items if isinstance(item.get("metrics"), dict)]
    current_limit_pcts = [state.get("current_limit_pct") for state in inverter_states if state.get("current_limit_pct") is not None]
    current_limit_enabled = [state.get("current_limit_enabled") for state in inverter_states if state.get("current_limit_enabled") is not None]
    profiles = sorted({str(metrics.get("profile")) for metrics in inverter_metrics_list if metrics.get("profile")})

    return {
        "amber": {
            "state": "ok" if market_health.get("ok") else ("stale" if market else "none"),
            "age_s": market_health.get("age_s"),
            "interval_end_utc": market_prices.get("interval_end_utc"),
            "import_c": market_prices.get("import_c_per_kwh"),
            "feedin_c": _customer_feedin_c(market_prices),
            "import_power_w": market_metrics.get("import_power_w"),
            "feedin_power_w": market_metrics.get("feedin_power_w"),
            "module_count": len(market_items),
        },
        "alpha": {
            "enabled": any(bool(item.get("enabled")) for item in battery_items) if battery_items else None,
            "ok": all(bool(health.get("ok")) for health in battery_healths) if battery_healths else None,
            "age_s": _max_optional_number([health.get("age_s") for health in battery_healths]),
            "sys_sn": None
            if not battery_metrics_list
            else [
                metrics.get("sys_sn")
                for metrics in battery_metrics_list
                if metrics.get("sys_sn") is not None
            ],
            "soc_pct": _avg_optional_number([state.get("soc_pct") for state in battery_states]),
            "batt_state": battery_mode,
            "pload_w": _sum_optional_number([state.get("load_w") for state in battery_states]),
            "pbat_w": _sum_optional_number([state.get("power_w") for state in battery_states]),
            "pgrid_w": _sum_optional_number([metrics.get("pgrid_w") for metrics in battery_metrics_list]),
            "charge_w": _sum_optional_number([state.get("charge_w") for state in battery_states]),
            "discharge_w": _sum_optional_number([state.get("discharge_w") for state in battery_states]),
            "module_count": len(battery_items),
            "site_power_modules": sorted(
                {
                    str(telemetry.get("site_power_role"))
                    for telemetry in battery_telemetry_list
                    if telemetry.get("site_power_role")
                }
            )
            or None,
        },
        "goodwe": {
            "gen_w": _sum_optional_number([state.get("generation_w") for state in inverter_states]),
            "pv_est_w": _sum_optional_number([state.get("available_w") for state in inverter_states]),
            "feed_w": _sum_optional_number([state.get("feed_w") for state in inverter_states]),
            "pwr_limit_fn": None
            if not inverter_metrics_list
            else sorted(
                {
                    str(metrics.get("pwr_limit_fn"))
                    for metrics in inverter_metrics_list
                    if metrics.get("pwr_limit_fn") is not None
                }
            ),
            "meter_ok": all(bool(metrics.get("meter_ok")) for metrics in inverter_metrics_list) if inverter_metrics_list else None,
            "wifi_pct": _min_optional_number([metrics.get("wifi_pct") for metrics in inverter_metrics_list]),
            "temp_c": _max_optional_number([metrics.get("temp_c") for metrics in inverter_metrics_list]),
            "profile": profiles if profiles else None,
            "current_limit": {
                "enabled": current_limit_enabled[0] if len(set(current_limit_enabled)) == 1 and current_limit_enabled else None,
                "pct": current_limit_pcts[0] if len(set(current_limit_pcts)) == 1 and current_limit_pcts else None,
                "pct10": None
                if not current_limit_pcts or len(set(current_limit_pcts)) != 1
                else int(current_limit_pcts[0]) * 10,
            },
            "module_count": len(inverter_items),
        },
    }


def normalize_event_payload(data: Any) -> Any:
    if not isinstance(data, dict):
        return data
    if "modules" not in data or "sources" in data:
        return data
    data["sources"] = legacy_sources_from_event(data)

    decision = data.get("decision")
    if isinstance(decision, dict):
        meta = decision.get("metadata") if isinstance(decision.get("metadata"), dict) else {}
        if "export_costs" not in decision and "export_costs" in meta:
            decision["export_costs"] = meta.get("export_costs")
        if "want_pct" not in decision and "want_pct" in meta:
            decision["want_pct"] = meta.get("want_pct")
        if "want_enabled" not in decision and "want_enabled" in meta:
            decision["want_enabled"] = meta.get("want_enabled")
        if "target_w" not in decision and "target_site_generation_w" in decision:
            decision["target_w"] = decision.get("target_site_generation_w")
    return data
