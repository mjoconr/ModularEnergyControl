from __future__ import annotations

from typing import Any


def normalize_event_payload(data: Any) -> Any:
    if not isinstance(data, dict):
        return data
    if "modules" not in data or "sources" in data:
        return data

    modules = data.get("modules") or {}
    market_group = modules.get("market") or {}
    battery_group = modules.get("batteries") or {}
    inverter_group = modules.get("inverters") or {}

    market = next(iter(market_group.values()), {}) if isinstance(market_group, dict) else {}
    battery = next(iter(battery_group.values()), {}) if isinstance(battery_group, dict) else {}
    inverter = next(iter(inverter_group.values()), {}) if isinstance(inverter_group, dict) else {}

    market_prices = market.get("prices") if isinstance(market.get("prices"), dict) else {}
    market_health = market.get("health") if isinstance(market.get("health"), dict) else {}
    battery_state = battery.get("state") if isinstance(battery.get("state"), dict) else {}
    battery_health = battery.get("health") if isinstance(battery.get("health"), dict) else {}
    battery_metrics = battery.get("metrics") if isinstance(battery.get("metrics"), dict) else {}
    inverter_state = inverter.get("state") if isinstance(inverter.get("state"), dict) else {}
    inverter_metrics = inverter.get("metrics") if isinstance(inverter.get("metrics"), dict) else {}

    data["sources"] = {
        "amber": {
            "state": "ok" if market_health.get("ok") else ("stale" if market else "none"),
            "age_s": market_health.get("age_s"),
            "interval_end_utc": market_prices.get("interval_end_utc"),
            "import_c": market_prices.get("import_c_per_kwh"),
            "feedin_c": market_prices.get("export_c_per_kwh"),
            "import_power_w": market.get("metrics", {}).get("import_power_w") if isinstance(market.get("metrics"), dict) else None,
            "feedin_power_w": market.get("metrics", {}).get("feedin_power_w") if isinstance(market.get("metrics"), dict) else None,
        },
        "alpha": {
            "enabled": battery.get("enabled"),
            "ok": battery_health.get("ok"),
            "age_s": battery_health.get("age_s"),
            "sys_sn": battery_metrics.get("sys_sn"),
            "soc_pct": battery_state.get("soc_pct"),
            "batt_state": battery_state.get("mode"),
            "pload_w": battery_state.get("load_w"),
            "pbat_w": battery_state.get("power_w"),
            "pgrid_w": battery_metrics.get("pgrid_w"),
            "charge_w": battery_state.get("charge_w"),
            "discharge_w": battery_state.get("discharge_w"),
        },
        "goodwe": {
            "gen_w": inverter_state.get("generation_w"),
            "pv_est_w": inverter_state.get("available_w"),
            "feed_w": inverter_state.get("feed_w"),
            "pwr_limit_fn": inverter_metrics.get("pwr_limit_fn"),
            "meter_ok": inverter_metrics.get("meter_ok"),
            "wifi_pct": inverter_metrics.get("wifi_pct"),
            "temp_c": inverter_metrics.get("temp_c"),
            "profile": inverter_metrics.get("profile"),
            "current_limit": {
                "enabled": inverter_state.get("current_limit_enabled"),
                "pct": inverter_state.get("current_limit_pct"),
                "pct10": None
                if inverter_state.get("current_limit_pct") is None
                else int(inverter_state.get("current_limit_pct")) * 10,
            },
        },
    }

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
