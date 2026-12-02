from __future__ import annotations

import json
from pathlib import Path
from typing import Any


DEFAULTS: dict[str, Any] = {
    "export_cost_threshold_c": 0.0,
    "goodwe_rated_w": 5000,
    "goodwe_always_enabled": True,
    "limit_smoothing": 0.2,
    "alphaess_pbat_idle_threshold_w": 50,
    "alphaess_full_soc_pct": 99.5,
    "alphaess_pgrid_autodetect": True,
    "alphaess_grid_feedback_gain": 1.0,
    "alphaess_grid_import_bias_w": 50,
    "alphaess_grid_import_bias_w_when_not_full": 0,
    "alphaess_avoid_discharge_when_full": True,
    "alphaess_avoid_discharge_boost_max_w": 300,
    "alphaess_auto_charge_below_soc_pct": 99.5,
    "alphaess_auto_charge_w": 1500,
    "alphaess_auto_charge_max_w": 3000,
    "alphaess_export_allow_w": 50,
    "alphaess_charge_seek_enable": True,
    "alphaess_charge_seek_interval_sec": 10.0,
    "alphaess_charge_seek_step_w": 100,
    "alphaess_charge_seek_max_w": 3000,
    "alphaess_charge_seek_max_offset_w": 1500,
    "alphaess_charge_seek_max_step_w": 2000,
    "alphaess_charge_seek_reduce_gain": 1.0,
}


def _pct_from_watts(target_w: int, rated_w: int) -> int:
    if rated_w <= 0:
        return 0
    pct = int(round((float(target_w) / float(rated_w)) * 100.0))
    if pct < 0:
        return 0
    if pct > 100:
        return 100
    return pct


def _load_case_data() -> list[dict[str, Any]]:
    path = Path(__file__).with_name("fixtures") / "legacy_policy_cases.json"
    return json.loads(path.read_text(encoding="utf-8"))


def evaluate_legacy_case(case: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    cfg.update(case.get("config", {}))

    amber = dict(case.get("amber", {}))
    alpha = dict(case.get("alpha", {}))
    runtime = dict(case.get("runtime", {}))
    state = dict(case.get("state", {}))

    amber_ok = bool(amber.get("ok", False))
    feed_c = amber.get("feed_c")
    threshold = float(cfg["export_cost_threshold_c"])

    if amber_ok:
        fc = float(feed_c) if feed_c is not None else float("nan")
        if fc != fc:  # nan
            export_costs = True
            amber_state = "ok"
        else:
            export_costs = fc <= threshold
            amber_state = "ok"
    else:
        export_costs = True
        amber_state = "stale" if amber.get("present", True) else "none"

    rated_w = int(cfg["goodwe_rated_w"])
    target_reason = "export_allowed"
    charge_seek_w = float(state.get("charge_seek_w", 0.0))
    previous_pct = state.get("last_limit_pct")
    if export_costs:
        alpha_enabled = bool(alpha.get("enabled", True))
        alpha_ok = bool(alpha.get("ok", False))
        if not alpha_ok:
            target_w = 0
            target_reason = "alpha_stale" if alpha_enabled else "alpha_disabled"
        else:
            pload_w = max(0, int(alpha.get("pload_w") or 0))
            measured_charge_w = int(alpha.get("charge_w") or 0)
            desired_charge_w = int(measured_charge_w)
            batt_state = str(alpha.get("batt_state") or "").strip().lower()
            battery_is_charging = batt_state == "charging" and (
                measured_charge_w >= int(cfg["alphaess_pbat_idle_threshold_w"])
            )

            soc = alpha.get("soc_pct")
            soc_f = float(soc) if soc is not None else None
            battery_full = soc_f is not None and soc_f >= float(cfg["alphaess_full_soc_pct"])

            grid_import_w_ctrl = int(alpha.get("grid_import_w") or 0)
            grid_export_w_ctrl = int(alpha.get("grid_export_w") or 0)
            grid_note = ""
            if bool(cfg["alphaess_pgrid_autodetect"]) and alpha.get("pgrid_w_raw") is not None:
                gen_for_balance = runtime.get("gen_w")
                if gen_for_balance is None:
                    gen_for_balance = runtime.get("pv_est_w")
                pbat_w = alpha.get("pbat_w")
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
            elif bool(cfg["alphaess_charge_seek_enable"]) and alpha.get("pgrid_w_raw") is not None:
                if charge_seek_w < 0.0:
                    charge_seek_w = 0.0

                max_offset_w = float(cfg["alphaess_charge_seek_max_offset_w"])
                max_desired_w = float(cfg["alphaess_charge_seek_max_w"])
                if max_desired_w > 0:
                    max_offset_w = min(max_offset_w, max(0.0, max_desired_w - float(measured_charge_w)))

                if soc_f is not None:
                    if soc_f >= 97.0:
                        max_offset_w = min(max_offset_w, 200.0)
                    elif soc_f >= 95.0:
                        max_offset_w = min(max_offset_w, 500.0)

                export_w = float(grid_export_w_ctrl)
                allow_w = float(cfg["alphaess_export_allow_w"])
                if float(state.get("elapsed_since_seek_update_sec", 9999.0)) >= float(
                    cfg["alphaess_charge_seek_interval_sec"]
                ):
                    if export_w > allow_w:
                        excess = export_w - allow_w
                        reduce_w = min(
                            float(cfg["alphaess_charge_seek_max_step_w"]),
                            excess * float(cfg["alphaess_charge_seek_reduce_gain"]),
                        )
                        charge_seek_w = max(0.0, charge_seek_w - reduce_w)
                    else:
                        inc_w = min(
                            float(cfg["alphaess_charge_seek_max_step_w"]),
                            float(cfg["alphaess_charge_seek_step_w"]),
                        )
                        if inc_w > 0:
                            charge_seek_w = min(max_offset_w, charge_seek_w + inc_w)

                charge_seek_w = min(max_offset_w, max(0.0, charge_seek_w))
                desired_charge_w = int(round(max(0.0, float(measured_charge_w) + charge_seek_w)))
                seek_dbg = (
                    f" seek_off={int(round(charge_seek_w))}W exp={int(round(grid_export_w_ctrl))}W "
                    f"allow={int(cfg['alphaess_export_allow_w'])}W{grid_note}"
                )

            auto_add_w = 0
            if (
                soc_f is not None
                and int(cfg["alphaess_auto_charge_w"]) > 0
                and float(cfg["alphaess_auto_charge_below_soc_pct"]) > 0
            ):
                if soc_f < float(cfg["alphaess_auto_charge_below_soc_pct"]) and not battery_is_charging:
                    cap = int(
                        max(
                            0,
                            min(
                                int(cfg["alphaess_auto_charge_w"]),
                                int(cfg["alphaess_auto_charge_max_w"]),
                            ),
                        )
                    )
                    if cap > desired_charge_w:
                        auto_add_w = cap - desired_charge_w
                        desired_charge_w = cap

            base_w = max(0, pload_w + desired_charge_w)
            target_w_f = float(base_w)
            pgrid_w = alpha.get("pgrid_w")
            bias_w = None
            avoid_discharge_w = 0
            if pgrid_w is not None:
                target_w_f += float(cfg["alphaess_grid_feedback_gain"]) * float(grid_import_w_ctrl)
                target_w_f -= float(cfg["alphaess_grid_feedback_gain"]) * float(grid_export_w_ctrl)

                bias_w = (
                    int(cfg["alphaess_grid_import_bias_w"])
                    if battery_full
                    else int(cfg["alphaess_grid_import_bias_w_when_not_full"])
                )

                if (
                    bool(cfg["alphaess_avoid_discharge_when_full"])
                    and battery_full
                    and desired_charge_w <= int(cfg["alphaess_pbat_idle_threshold_w"])
                ):
                    bias_w = 0
                    pbat_i = int(alpha.get("pbat_w") or 0)
                    if pbat_i <= -int(cfg["alphaess_pbat_idle_threshold_w"]):
                        avoid_discharge_w = int(
                            min(int(cfg["alphaess_avoid_discharge_boost_max_w"]), max(0, -pbat_i))
                        )
                        if avoid_discharge_w > 0:
                            target_w_f += float(avoid_discharge_w)

                target_w_f -= float(bias_w)

            target_w = int(round(max(0.0, min(float(rated_w), target_w_f))))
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
    prev_pct = target_pct_raw if previous_pct is None else int(previous_pct)
    smoothing = float(cfg["limit_smoothing"])
    if smoothing > 0.0:
        target_pct = int(round((float(prev_pct) * smoothing) + (float(target_pct_raw) * (1.0 - smoothing))))
    else:
        target_pct = int(target_pct_raw)
    target_pct = max(0, min(100, int(target_pct)))
    target_w = int(round((target_pct / 100.0) * rated_w))
    want_enabled = 1 if (export_costs or bool(cfg["goodwe_always_enabled"])) else 0

    return {
        "amber_state": amber_state,
        "export_costs": bool(export_costs),
        "target_w": int(target_w),
        "want_pct": int(target_pct),
        "want_enabled": int(want_enabled),
        "reason": target_reason,
    }
