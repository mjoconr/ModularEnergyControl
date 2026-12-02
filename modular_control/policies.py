from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .config import ModuleConfig
from .contracts import PolicyDecision, SiteSnapshot
from .interfaces import ModuleDescriptor, PolicyModule


def _pct_from_watts(target_w: int, rated_w: int) -> int:
    if rated_w <= 0:
        return 0
    pct = int(round((float(target_w) / float(rated_w)) * 100.0))
    if pct < 0:
        return 0
    if pct > 100:
        return 100
    return pct


def _coerce_policy_tuning(settings: dict[str, Any]) -> dict[str, Any]:
    generic = dict(settings.get("tuning", {}))
    legacy = dict(settings.get("alpha_compatible_tuning", {}))
    if not legacy:
        return generic

    mapping = {
        "pbat_idle_threshold_w": "battery_idle_threshold_w",
        "max_stale_sec": "battery_max_stale_sec",
        "full_soc_pct": "battery_full_soc_pct",
        "pgrid_autodetect": "site_grid_power_autodetect",
        "grid_feedback_gain": "site_grid_feedback_gain",
        "grid_import_bias_full_w": "grid_import_bias_full_w",
        "grid_import_bias_not_full_w": "grid_import_bias_not_full_w",
        "avoid_discharge_when_full": "avoid_battery_discharge_when_full",
        "avoid_discharge_boost_max_w": "avoid_battery_discharge_boost_max_w",
        "auto_charge_below_soc_pct": "battery_auto_charge_below_soc_pct",
        "auto_charge_w": "battery_auto_charge_w",
        "auto_charge_max_w": "battery_auto_charge_max_w",
        "export_allow_w": "export_allow_w",
        "charge_seek_enable": "charge_seek_enable",
        "charge_seek_interval_sec": "charge_seek_interval_sec",
        "charge_seek_step_w": "charge_seek_step_w",
        "charge_seek_max_w": "charge_seek_max_w",
        "charge_seek_max_offset_w": "charge_seek_max_offset_w",
        "charge_seek_max_step_w": "charge_seek_max_step_w",
        "charge_seek_reduce_gain": "charge_seek_reduce_gain",
        "stale_hold_last_target_sec": "stale_hold_last_target_sec",
        "stale_hold_max_soc_pct": "stale_hold_max_soc_pct",
        "stale_hold_derate_pct": "stale_hold_derate_pct",
        "stale_hold_charge_cap_w": "stale_hold_charge_cap_w",
    }
    migrated = {mapping[key]: value for key, value in legacy.items() if key in mapping}
    migrated.update(generic)
    return migrated


def _select_policy_battery(snapshot: SiteSnapshot):
    if not snapshot.batteries:
        return None
    ranked = sorted(
        snapshot.batteries,
        key=lambda item: (
            0 if item.health.ok else 1,
            0 if item.telemetry.get("site_power_role") == "primary" else 1,
            0 if item.telemetry.get("provides_site_load") else 1,
            item.module_id,
        ),
    )
    return ranked[0]


@dataclass
class SiteExportCostGuardPolicy(PolicyModule):
    descriptor: ModuleDescriptor
    settings: dict[str, Any]

    @classmethod
    def from_config(cls, config: ModuleConfig) -> "SiteExportCostGuardPolicy":
        return cls(
            descriptor=ModuleDescriptor(
                role="policy",
                module_id=config.id,
                module_type=config.type,
                enabled=config.enabled,
                settings=dict(config.settings),
            ),
            settings=dict(config.settings),
        )

    def describe(self) -> ModuleDescriptor:
        return self.descriptor

    def _stale_alpha_fallback_target(
        self,
        battery,
        state: dict[str, Any],
        tuning: dict[str, Any],
        *,
        max_stale_sec: int,
    ) -> tuple[int | None, str | None]:
        if battery is None or battery.load_w is None:
            return None, None
        hold_sec = int(tuning.get("stale_hold_last_target_sec", 0))
        if hold_sec <= 0:
            return None, None
        age_s = battery.health.age_s
        if age_s is None or int(age_s) > (int(max_stale_sec) + hold_sec):
            return None, None
        soc_f = float(battery.soc_pct) if battery.soc_pct is not None else None
        max_soc_pct = float(tuning.get("stale_hold_max_soc_pct", 90.0))
        if soc_f is None or soc_f >= max_soc_pct:
            return None, None

        last_target_w = int(state.get("last_alpha_live_target_w", 0) or 0)
        if last_target_w <= 0:
            return None, None

        derate_pct = float(tuning.get("stale_hold_derate_pct", 15.0))
        charge_cap_w = int(tuning.get("stale_hold_charge_cap_w", tuning.get("auto_charge_max_w", 3000)))
        pload_w = max(0, int(battery.load_w or 0))
        fallback_cap_target_w = pload_w + max(0, charge_cap_w)
        derated_target_w = int(round(last_target_w * max(0.0, (100.0 - derate_pct)) / 100.0))
        target_w = max(0, min(derated_target_w, fallback_cap_target_w))
        reason = (
            f"alpha_stale_hold age={int(age_s)}s "
            f"last={last_target_w}W derate={int(round(derate_pct))}% "
            f"soc={soc_f:.1f}% cap={charge_cap_w}W"
        )
        return target_w, reason

    def decide(self, snapshot: SiteSnapshot, state: dict[str, Any]) -> PolicyDecision:
        tuning = _coerce_policy_tuning(self.settings)
        threshold = float(self.settings.get("export_price_threshold_c_per_kwh", 0.0))
        smoothing = float(self.settings.get("limit_smoothing", 0.2))
        rated_w = max(0, sum(int(item.rated_w) for item in snapshot.inverters if item.enabled))

        market = snapshot.market
        amber_ok = bool(market is not None and market.health.ok and market.export_price_c_per_kwh is not None)
        feed_c = market.export_price_c_per_kwh if market is not None else None
        if amber_ok:
            fc = float(feed_c) if feed_c is not None else float("nan")
            if fc != fc:
                export_costs = True
                amber_state = "ok"
            else:
                # Amber API export price: positive means exporting costs money,
                # negative means you are paid. The UI shows the opposite sign
                # ("paid for export") so it matches the Amber app. Do not flip
                # this comparison. threshold 0.5 stops export once it costs
                # more than 0.5 c/kWh.
                export_costs = fc > threshold
                amber_state = "ok"
        else:
            export_costs = True
            amber_state = "stale" if market is not None else "none"

        battery = _select_policy_battery(snapshot)
        target_reason = "export_allowed"
        charge_seek_w = float(state.get("charge_seek_w", 0.0))

        if export_costs:
            battery_enabled = battery is not None
            battery_ok = bool(battery is not None and battery.health.ok and battery.load_w is not None)
            if not battery_ok:
                fallback_target_w, fallback_reason = self._stale_alpha_fallback_target(
                    battery,
                    state,
                    tuning,
                    max_stale_sec=int(tuning.get("battery_max_stale_sec", 30)),
                )
                if fallback_target_w is not None and fallback_reason is not None:
                    target_w = fallback_target_w
                    target_reason = fallback_reason
                else:
                    target_w = 0
                    target_reason = "alpha_stale" if battery_enabled else "alpha_disabled"
            else:
                assert battery is not None
                pload_w = max(0, int(battery.load_w or 0))
                measured_charge_w = int(battery.charge_w or 0)
                desired_charge_w = int(measured_charge_w)
                batt_state = str(battery.state or "").strip().lower()
                idle_threshold = int(tuning.get("battery_idle_threshold_w", 50))
                battery_is_charging = batt_state == "charging" and measured_charge_w >= idle_threshold

                soc_f = float(battery.soc_pct) if battery.soc_pct is not None else None
                full_soc_pct = float(tuning.get("battery_full_soc_pct", 99.5))
                battery_full = soc_f is not None and soc_f >= full_soc_pct

                grid_import_w_ctrl = int(battery.grid_import_w or 0)
                grid_export_w_ctrl = int(battery.grid_export_w or 0)
                grid_note = ""
                pgrid_w_raw = battery.metrics.get("pgrid_w_raw", battery.metrics.get("grid_power_w"))
                telemetry_grid_confident = bool(
                    battery.telemetry.get("provides_site_grid")
                    or pgrid_w_raw is not None
                    or battery.metrics.get("pgrid_w") is not None
                )
                pbat_w = battery.power_w
                if bool(tuning.get("site_grid_power_autodetect", True)) and telemetry_grid_confident and pgrid_w_raw is not None:
                    gen_for_balance = snapshot.totals.generation_w
                    if gen_for_balance is None and snapshot.inverters:
                        gen_for_balance = snapshot.inverters[0].generation_w
                    if gen_for_balance is None and snapshot.inverters:
                        gen_for_balance = snapshot.inverters[0].available_w
                    if gen_for_balance is not None and pbat_w is not None:
                        pred_net_export_w = int(gen_for_balance) - int(pload_w) - int(pbat_w)
                        cand1_net_export_w = int(grid_export_w_ctrl) - int(grid_import_w_ctrl)
                        cand2_net_export_w = -cand1_net_export_w
                        if abs(pred_net_export_w) >= 200 and (
                            abs(cand1_net_export_w - pred_net_export_w)
                            > (abs(cand2_net_export_w - pred_net_export_w) + 50)
                        ):
                            grid_import_w_ctrl, grid_export_w_ctrl = grid_export_w_ctrl, grid_import_w_ctrl
                            grid_note = " pgrid_sign=flip"

                seek_dbg = ""
                if battery_full:
                    charge_seek_w = 0.0
                elif bool(tuning.get("charge_seek_enable", True)) and telemetry_grid_confident and pgrid_w_raw is not None:
                    if charge_seek_w < 0.0:
                        charge_seek_w = 0.0
                    max_offset_w = float(tuning.get("charge_seek_max_offset_w", 1500))
                    max_desired_w = float(tuning.get("charge_seek_max_w", tuning.get("auto_charge_max_w", 3000)))
                    if max_desired_w > 0:
                        max_offset_w = min(max_offset_w, max(0.0, max_desired_w - float(measured_charge_w)))
                    if soc_f is not None:
                        if soc_f >= 97.0:
                            max_offset_w = min(max_offset_w, 200.0)
                        elif soc_f >= 95.0:
                            max_offset_w = min(max_offset_w, 500.0)
                    export_w = float(grid_export_w_ctrl)
                    allow_w = float(tuning.get("export_allow_w", 50))
                    last_seek_ts = float(state.get("last_seek_update_ts", 0.0))
                    now_ts = snapshot.ts_utc.timestamp()
                    seek_interval = float(tuning.get("charge_seek_interval_sec", 10.0))
                    if (now_ts - last_seek_ts) >= seek_interval:
                        state["last_seek_update_ts"] = now_ts
                        if export_w > allow_w:
                            excess = export_w - allow_w
                            reduce_w = min(
                                float(tuning.get("charge_seek_max_step_w", 2000)),
                                excess * float(tuning.get("charge_seek_reduce_gain", 1.0)),
                            )
                            charge_seek_w = max(0.0, charge_seek_w - reduce_w)
                        else:
                            inc_w = min(
                                float(tuning.get("charge_seek_max_step_w", 2000)),
                                float(tuning.get("charge_seek_step_w", 100)),
                            )
                            if inc_w > 0:
                                charge_seek_w = min(max_offset_w, charge_seek_w + inc_w)
                    charge_seek_w = min(max_offset_w, max(0.0, charge_seek_w))
                    desired_charge_w = int(round(max(0.0, float(measured_charge_w) + charge_seek_w)))
                    seek_dbg = (
                        f" seek_off={int(round(charge_seek_w))}W exp={int(round(grid_export_w_ctrl))}W "
                        f"allow={int(tuning.get('export_allow_w', 50))}W{grid_note}"
                    )

                auto_add_w = 0
                auto_charge_w = int(tuning.get("battery_auto_charge_w", 1500))
                auto_charge_max_w = int(tuning.get("battery_auto_charge_max_w", 3000))
                auto_charge_below = float(tuning.get("battery_auto_charge_below_soc_pct", full_soc_pct))
                if soc_f is not None and auto_charge_w > 0 and auto_charge_below > 0:
                    if soc_f < auto_charge_below and not battery_is_charging:
                        cap = int(max(0, min(auto_charge_w, auto_charge_max_w)))
                        if cap > desired_charge_w:
                            auto_add_w = cap - desired_charge_w
                            desired_charge_w = cap

                base_w = max(0, pload_w + desired_charge_w)
                target_w_f = float(base_w)
                bias_w = None
                avoid_discharge_w = 0
                pgrid_w = battery.metrics.get("pgrid_w", battery.metrics.get("grid_power_w"))
                if telemetry_grid_confident and pgrid_w is not None:
                    gain = float(tuning.get("site_grid_feedback_gain", 1.0))
                    target_w_f += gain * float(grid_import_w_ctrl)
                    target_w_f -= gain * float(grid_export_w_ctrl)
                    bias_w = int(tuning.get("grid_import_bias_full_w", 50)) if battery_full else int(
                        tuning.get("grid_import_bias_not_full_w", 0)
                    )
                    if bool(tuning.get("avoid_battery_discharge_when_full", True)) and battery_full and desired_charge_w <= idle_threshold:
                        bias_w = 0
                        pbat_i = int(pbat_w or 0)
                        if pbat_i <= -idle_threshold:
                            avoid_discharge_w = int(
                                min(int(tuning.get("avoid_battery_discharge_boost_max_w", 300)), max(0, -pbat_i))
                            )
                            if avoid_discharge_w > 0:
                                target_w_f += float(avoid_discharge_w)
                    target_w_f -= float(bias_w)
                else:
                    bias_w = int(tuning.get("grid_import_bias_full_w", 50)) if battery_full else int(
                        tuning.get("grid_import_bias_not_full_w", 0)
                    )

                target_w = int(round(max(0.0, min(float(rated_w), target_w_f))))
                state["last_battery_live_target_w"] = int(target_w)
                state["last_alpha_live_target_w"] = int(target_w)
                target_reason = f"pload={pload_w}W charge={desired_charge_w}W(meas={measured_charge_w}W)"
                if auto_add_w:
                    target_reason += f"(auto+{auto_add_w}W)"
                if pgrid_w is not None:
                    target_reason += f" full={battery_full} bias={bias_w}W"
                else:
                    target_reason += f" full={battery_full}"
                if avoid_discharge_w:
                    target_reason += f" avoid_discharge=+{avoid_discharge_w}W"
                target_reason += seek_dbg
        else:
            target_w = rated_w

        target_pct_raw = _pct_from_watts(target_w, rated_w)
        prev_pct = target_pct_raw if state.get("last_limit_pct") is None else int(state["last_limit_pct"])
        if smoothing > 0.0:
            target_pct = int(round((float(prev_pct) * smoothing) + (float(target_pct_raw) * (1.0 - smoothing))))
        else:
            target_pct = int(target_pct_raw)
        target_pct = max(0, min(100, int(target_pct)))
        target_w = int(round((target_pct / 100.0) * rated_w))
        want_enabled = 1 if (export_costs or bool(self.settings.get("goodwe_always_enabled", True))) else 0

        state["charge_seek_w"] = charge_seek_w
        state["last_limit_pct"] = target_pct

        return PolicyDecision(
            policy_id=self.descriptor.module_id,
            target_site_generation_w=int(target_w),
            export_allowed=not bool(export_costs),
            export_price_threshold_c_per_kwh=threshold,
            reason=target_reason,
            metadata={
                "amber_state": amber_state,
                "export_costs": bool(export_costs),
                "want_pct": int(target_pct),
                "want_enabled": int(want_enabled),
                "charge_seek_w": float(charge_seek_w),
                "battery_module_id": None if battery is None else battery.module_id,
            },
        )
