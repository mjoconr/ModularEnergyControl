from __future__ import annotations

import unittest
from datetime import datetime, timezone

from modular_control.config import ModuleConfig
from modular_control.contracts import BatteryState, InverterState, MarketSignal, ModuleHealth, SiteSnapshot, SiteTotals
from modular_control.policies import SiteExportCostGuardPolicy
from tests.legacy_policy_model import _load_case_data


def _health(ok: bool) -> ModuleHealth:
    return ModuleHealth(ok=ok, stale=not ok, age_s=0)


def _policy_config(case: dict) -> ModuleConfig:
    cfg = dict(case.get("config", {}))
    return ModuleConfig(
        id="policy-a",
        type="site_export_cost_guard",
        settings={
            "export_price_threshold_c_per_kwh": cfg.get("export_cost_threshold_c", 0.0),
            "goodwe_always_enabled": cfg.get("goodwe_always_enabled", True),
            "limit_smoothing": cfg.get("limit_smoothing", 0.2),
            "alpha_compatible_tuning": {
                "pbat_idle_threshold_w": cfg.get("alphaess_pbat_idle_threshold_w", 50),
                "max_stale_sec": cfg.get("alphaess_max_stale_sec", 30),
                "full_soc_pct": cfg.get("alphaess_full_soc_pct", 99.5),
                "pgrid_autodetect": cfg.get("alphaess_pgrid_autodetect", True),
                "grid_feedback_gain": cfg.get("alphaess_grid_feedback_gain", 1.0),
                "grid_import_bias_full_w": cfg.get("alphaess_grid_import_bias_w", 50),
                "grid_import_bias_not_full_w": cfg.get("alphaess_grid_import_bias_w_when_not_full", 0),
                "avoid_discharge_when_full": cfg.get("alphaess_avoid_discharge_when_full", True),
                "avoid_discharge_boost_max_w": cfg.get("alphaess_avoid_discharge_boost_max_w", 300),
                "auto_charge_below_soc_pct": cfg.get("alphaess_auto_charge_below_soc_pct", 99.5),
                "auto_charge_w": cfg.get("alphaess_auto_charge_w", 1500),
                "auto_charge_max_w": cfg.get("alphaess_auto_charge_max_w", 3000),
                "export_allow_w": cfg.get("alphaess_export_allow_w", 50),
                "charge_seek_enable": cfg.get("alphaess_charge_seek_enable", True),
                "charge_seek_interval_sec": cfg.get("alphaess_charge_seek_interval_sec", 10.0),
                "charge_seek_step_w": cfg.get("alphaess_charge_seek_step_w", 100),
                "charge_seek_max_w": cfg.get("alphaess_charge_seek_max_w", 3000),
                "charge_seek_max_offset_w": cfg.get("alphaess_charge_seek_max_offset_w", 1500),
                "charge_seek_max_step_w": cfg.get("alphaess_charge_seek_max_step_w", 2000),
                "charge_seek_reduce_gain": cfg.get("alphaess_charge_seek_reduce_gain", 1.0),
                "stale_hold_last_target_sec": cfg.get("alphaess_stale_hold_last_target_sec", 0),
                "stale_hold_max_soc_pct": cfg.get("alphaess_stale_hold_max_soc_pct", 90.0),
                "stale_hold_derate_pct": cfg.get("alphaess_stale_hold_derate_pct", 15.0),
                "stale_hold_charge_cap_w": cfg.get("alphaess_stale_hold_charge_cap_w", 3000),
            },
        },
    )


def _snapshot_for_case(case: dict) -> SiteSnapshot:
    now = datetime.now(timezone.utc)
    amber = case.get("amber", {})
    alpha = case.get("alpha", {})
    runtime = case.get("runtime", {})

    market = None
    if amber.get("present", True):
        market = MarketSignal(
            module_id="amber-a",
            module_type="amber",
            enabled=True,
            health=_health(bool(amber.get("ok", False))),
            import_price_c_per_kwh=None,
            export_price_c_per_kwh=amber.get("feed_c"),
            metrics={"state": "ok" if amber.get("ok", False) else "stale"},
        )

    batteries = ()
    if alpha:
        ok = bool(alpha.get("ok", False))
        batteries = (
            BatteryState(
                module_id="alpha-a",
                module_type="alphaess_openapi",
                enabled=bool(alpha.get("enabled", True)),
                health=_health(ok),
                soc_pct=alpha.get("soc_pct"),
                power_w=alpha.get("pbat_w"),
                charge_w=alpha.get("charge_w"),
                discharge_w=alpha.get("discharge_w"),
                load_w=alpha.get("pload_w"),
                grid_import_w=alpha.get("grid_import_w"),
                grid_export_w=alpha.get("grid_export_w"),
                state=alpha.get("batt_state"),
                metrics={
                    "pgrid_w_raw": alpha.get("pgrid_w_raw"),
                    "pgrid_w": alpha.get("pgrid_w"),
                },
            ),
        )

    inverters = (
        InverterState(
            module_id="gw-a",
            module_type="goodwe_modbus",
            enabled=True,
            health=_health(True),
            rated_w=int(case.get("config", {}).get("goodwe_rated_w", 5000)),
            generation_w=runtime.get("gen_w"),
            available_w=runtime.get("pv_est_w"),
        ),
    )

    totals = SiteTotals(
        load_w=alpha.get("pload_w"),
        generation_w=runtime.get("gen_w"),
        battery_charge_w=alpha.get("charge_w"),
        battery_discharge_w=alpha.get("discharge_w"),
        grid_import_w=alpha.get("grid_import_w"),
        grid_export_w=alpha.get("grid_export_w"),
        battery_soc_pct=alpha.get("soc_pct"),
    )
    return SiteSnapshot(ts_utc=now, market=market, batteries=batteries, inverters=inverters, totals=totals)


class PolicyModuleTest(unittest.TestCase):
    def test_policy_matches_legacy_fixture_outputs(self) -> None:
        for case in _load_case_data():
            with self.subTest(case=case["name"]):
                policy = SiteExportCostGuardPolicy.from_config(_policy_config(case))
                state = dict(case.get("state", {}))
                if "elapsed_since_seek_update_sec" in state:
                    interval = float(case.get("config", {}).get("alphaess_charge_seek_interval_sec", 10.0))
                    state["last_seek_update_ts"] = _snapshot_for_case(case).ts_utc.timestamp() - float(
                        state["elapsed_since_seek_update_sec"]
                    )
                decision = policy.decide(_snapshot_for_case(case), state)
                expected = case["expected"]
                actual = {
                    "amber_state": decision.metadata["amber_state"],
                    "export_costs": decision.metadata["export_costs"],
                    "target_w": decision.target_site_generation_w,
                    "want_pct": decision.metadata["want_pct"],
                    "want_enabled": decision.metadata["want_enabled"],
                    "reason": decision.reason,
                }
                self.assertEqual(actual, expected)

    def test_policy_holds_conservative_target_for_short_alpha_stale_window(self) -> None:
        policy = SiteExportCostGuardPolicy.from_config(
            ModuleConfig(
                id="policy-a",
                type="site_export_cost_guard",
                settings={
                    "export_price_threshold_c_per_kwh": 0.0,
                    "limit_smoothing": 0.0,
                    "alpha_compatible_tuning": {
                        "max_stale_sec": 60,
                        "stale_hold_last_target_sec": 120,
                        "stale_hold_max_soc_pct": 90.0,
                        "stale_hold_derate_pct": 10.0,
                        "stale_hold_charge_cap_w": 5000,
                    },
                },
            )
        )
        now = datetime.now(timezone.utc)
        state: dict[str, object] = {}
        healthy_snapshot = SiteSnapshot(
            ts_utc=now,
            market=MarketSignal(
                module_id="amber-a",
                module_type="amber",
                enabled=True,
                health=_health(True),
                import_price_c_per_kwh=None,
                export_price_c_per_kwh=-1.0,
            ),
            batteries=(
                BatteryState(
                    module_id="alpha-a",
                    module_type="alphaess_openapi",
                    enabled=True,
                    health=ModuleHealth(ok=True, stale=False, age_s=0),
                    soc_pct=80.0,
                    charge_w=1500,
                    load_w=500,
                    state="charging",
                ),
            ),
            inverters=(
                InverterState(
                    module_id="gw-a",
                    module_type="goodwe_modbus",
                    enabled=True,
                    health=_health(True),
                    rated_w=5000,
                    generation_w=2000,
                ),
            ),
            totals=SiteTotals(load_w=500, generation_w=2000, battery_charge_w=1500, battery_soc_pct=80.0),
        )
        healthy_decision = policy.decide(healthy_snapshot, state)
        self.assertEqual(healthy_decision.target_site_generation_w, 2000)

        stale_snapshot = SiteSnapshot(
            ts_utc=now,
            market=healthy_snapshot.market,
            batteries=(
                BatteryState(
                    module_id="alpha-a",
                    module_type="alphaess_openapi",
                    enabled=True,
                    health=ModuleHealth(ok=False, stale=True, age_s=90),
                    soc_pct=80.0,
                    charge_w=1500,
                    load_w=500,
                    state="charging",
                ),
            ),
            inverters=healthy_snapshot.inverters,
            totals=healthy_snapshot.totals,
        )
        stale_decision = policy.decide(stale_snapshot, state)
        self.assertEqual(stale_decision.target_site_generation_w, 1800)
        self.assertIn("alpha_stale_hold", stale_decision.reason)

    def test_policy_fails_closed_when_alpha_stale_hold_conditions_not_met(self) -> None:
        policy = SiteExportCostGuardPolicy.from_config(
            ModuleConfig(
                id="policy-a",
                type="site_export_cost_guard",
                settings={
                    "export_price_threshold_c_per_kwh": 0.0,
                    "limit_smoothing": 0.0,
                    "alpha_compatible_tuning": {
                        "max_stale_sec": 60,
                        "stale_hold_last_target_sec": 120,
                        "stale_hold_max_soc_pct": 90.0,
                        "stale_hold_derate_pct": 10.0,
                        "stale_hold_charge_cap_w": 5000,
                    },
                },
            )
        )
        now = datetime.now(timezone.utc)
        state = {"last_alpha_live_target_w": 2000}
        stale_snapshot = SiteSnapshot(
            ts_utc=now,
            market=MarketSignal(
                module_id="amber-a",
                module_type="amber",
                enabled=True,
                health=_health(True),
                import_price_c_per_kwh=None,
                export_price_c_per_kwh=-1.0,
            ),
            batteries=(
                BatteryState(
                    module_id="alpha-a",
                    module_type="alphaess_openapi",
                    enabled=True,
                    health=ModuleHealth(ok=False, stale=True, age_s=250),
                    soc_pct=80.0,
                    charge_w=1500,
                    load_w=500,
                    state="charging",
                ),
            ),
            inverters=(
                InverterState(
                    module_id="gw-a",
                    module_type="goodwe_modbus",
                    enabled=True,
                    health=_health(True),
                    rated_w=5000,
                    generation_w=2000,
                ),
            ),
            totals=SiteTotals(load_w=500, generation_w=2000, battery_charge_w=1500, battery_soc_pct=80.0),
        )
        stale_decision = policy.decide(stale_snapshot, state)
        self.assertEqual(stale_decision.target_site_generation_w, 0)
        self.assertEqual(stale_decision.reason, "alpha_stale")

    def test_policy_supports_generic_tuning_and_prefers_primary_site_battery(self) -> None:
        policy = SiteExportCostGuardPolicy.from_config(
            ModuleConfig(
                id="policy-a",
                type="site_export_cost_guard",
                settings={
                    "export_price_threshold_c_per_kwh": 0.0,
                    "limit_smoothing": 0.0,
                    "tuning": {
                        "battery_idle_threshold_w": 50,
                        "battery_full_soc_pct": 99.5,
                        "battery_auto_charge_w": 1500,
                        "battery_auto_charge_max_w": 3000,
                        "battery_auto_charge_below_soc_pct": 99.5,
                        "site_grid_power_autodetect": False,
                        "site_grid_feedback_gain": 1.0,
                        "charge_seek_enable": False,
                    },
                },
            )
        )
        now = datetime.now(timezone.utc)
        snapshot = SiteSnapshot(
            ts_utc=now,
            market=MarketSignal(
                module_id="amber-a",
                module_type="amber",
                enabled=True,
                health=_health(True),
                import_price_c_per_kwh=None,
                export_price_c_per_kwh=-1.0,
            ),
            batteries=(
                BatteryState(
                    module_id="battery-secondary",
                    module_type="alphaess_openapi",
                    enabled=True,
                    health=_health(True),
                    soc_pct=50.0,
                    charge_w=100,
                    load_w=900,
                    telemetry={"site_power_role": "secondary"},
                ),
                BatteryState(
                    module_id="battery-primary",
                    module_type="alphaess_smile5_modbus",
                    enabled=True,
                    health=_health(True),
                    soc_pct=70.0,
                    charge_w=500,
                    load_w=1500,
                    state="charging",
                    telemetry={"site_power_role": "primary", "provides_site_load": True, "provides_site_grid": True},
                    metrics={"grid_power_w": 0},
                ),
            ),
            inverters=(
                InverterState(
                    module_id="gw-a",
                    module_type="goodwe_modbus",
                    enabled=True,
                    health=_health(True),
                    rated_w=5000,
                    generation_w=2200,
                ),
            ),
            totals=SiteTotals(load_w=1500, generation_w=2200, battery_charge_w=500, battery_soc_pct=70.0),
        )
        decision = policy.decide(snapshot, {})
        self.assertEqual(decision.target_site_generation_w, 2000)
        self.assertEqual(decision.metadata["battery_module_id"], "battery-primary")


if __name__ == "__main__":
    unittest.main()
