from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from typing import Any

from .config import ModuleConfig
from .contracts import (
    ActuationResult,
    BatteryState,
    InverterState,
    MarketSignal,
    ModuleCapabilities,
    ModuleHealth,
)
from .events import event_to_dict
from .interfaces import (
    BatteryModule,
    InverterModule,
    MarketModule,
    SinkModule,
)
from .policies import SiteExportCostGuardPolicy

import control as legacy_control

logger = logging.getLogger("modular_control.adapters")


def _module_health(
    ok: bool,
    *,
    stale: bool = False,
    message: str | None = None,
    age_s: int | None = None,
    observed_at: datetime | None = None,
) -> ModuleHealth:
    return ModuleHealth(ok=ok, stale=stale, message=message, age_s=age_s, observed_at=observed_at or datetime.now(timezone.utc))


def _age_s(now: datetime, observed_at: datetime) -> int:
    age = (now - observed_at).total_seconds()
    return max(0, int(age))


@dataclass
class AmberMarketModule(MarketModule):
    descriptor: Any
    client: Any
    max_stale_sec: int
    resolution_min: int
    fetch_usage: bool
    usage_resolution_min: int
    _cached_signal: MarketSignal | None = None
    _cached_at: float = 0.0
    _last_success_signal: MarketSignal | None = None
    _last_success_at: datetime | None = None

    @classmethod
    def from_config(cls, config: ModuleConfig) -> "AmberMarketModule":
        settings = dict(config.settings)
        client = legacy_control.AmberClient(
            site_id=str(settings.get("site_id", "")),
            api_key=str(settings.get("api_key", "")),
            timeout=float(settings.get("timeout_sec", 10.0)),
        )
        return cls(
            descriptor=_descriptor("market", config),
            client=client,
            max_stale_sec=int(settings.get("max_stale_sec", 900)),
            resolution_min=int(settings.get("resolution_min", 5)),
            fetch_usage=bool(settings.get("fetch_usage", True)),
            usage_resolution_min=int(settings.get("usage_resolution_min", 5)),
        )

    def describe(self):
        return self.descriptor

    def _signal_with_age(self, signal: MarketSignal, now: datetime, *, message: str | None = None) -> MarketSignal:
        observed_at = self._last_success_at or now
        age_s = _age_s(now, observed_at)
        ok = signal.export_price_c_per_kwh is not None and age_s <= int(self.max_stale_sec)
        return replace(
            signal,
            health=_module_health(
                ok=ok,
                stale=not ok,
                message=message,
                age_s=age_s,
                observed_at=observed_at,
            ),
            metrics=dict(signal.metrics) | {"state": "ok" if ok else "stale", "age_s": age_s},
        )

    def poll(self, now: datetime) -> MarketSignal | None:
        now_ts = now.timestamp()
        if self._cached_signal is not None and (now_ts - self._cached_at) < 1.0:
            return self._signal_with_age(self._cached_signal, now)

        import_c = None
        feedin_c = None
        interval_end = None
        raw_prices = None
        raw_usage = None
        import_power_w = None
        feedin_power_w = None
        error = None
        try:
            import_c, feedin_c, _, interval_end, raw_prices = self.client.get_current_prices(
                resolution_min=self.resolution_min
            )
            if self.fetch_usage:
                today = date.today().isoformat()
                try:
                    raw_usage = self.client.get_usage(today, today, resolution_min=self.usage_resolution_min)
                except Exception:
                    raw_usage = self.client.get_usage(today, today, resolution_min=30)
                poller = legacy_control.AmberPoller.__new__(legacy_control.AmberPoller)
                import_power_w, feedin_power_w, raw_usage = poller._extract_usage_powers(raw_usage, interval_end)
        except Exception as exc:
            error = str(exc)

        if error is None and feedin_c is not None:
            signal = MarketSignal(
                module_id=self.descriptor.module_id,
                module_type=self.descriptor.module_type,
                enabled=self.descriptor.enabled,
                health=_module_health(ok=True, stale=False, message=None, age_s=0, observed_at=now),
                import_price_c_per_kwh=import_c,
                export_price_c_per_kwh=feedin_c,
                interval_end_utc=interval_end,
                resolution_min=self.resolution_min,
                metrics={
                    "state": "ok",
                    "import_power_w": import_power_w,
                    "feedin_power_w": feedin_power_w,
                    "age_s": 0,
                },
                raw={"prices": raw_prices, "usage": raw_usage} if (raw_prices is not None or raw_usage is not None) else None,
            )
            self._last_success_signal = signal
            self._last_success_at = now
            self._cached_signal = signal
            self._cached_at = now_ts
            return signal

        if self._last_success_signal is not None:
            signal = self._signal_with_age(self._last_success_signal, now, message=error)
            self._cached_signal = signal
            self._cached_at = now_ts
            return signal

        signal = MarketSignal(
            module_id=self.descriptor.module_id,
            module_type=self.descriptor.module_type,
            enabled=self.descriptor.enabled,
            health=_module_health(ok=False, stale=True, message=error, age_s=None, observed_at=now),
            import_price_c_per_kwh=import_c,
            export_price_c_per_kwh=feedin_c,
            interval_end_utc=interval_end,
            resolution_min=self.resolution_min,
            metrics={
                "state": "stale",
                "import_power_w": import_power_w,
                "feedin_power_w": feedin_power_w,
                "age_s": None,
            },
            raw={"prices": raw_prices, "usage": raw_usage} if (raw_prices is not None or raw_usage is not None) else None,
        )
        self._cached_signal = signal
        self._cached_at = now_ts
        return signal


class AlphaEssBatteryModule(BatteryModule):
    def __init__(self, descriptor: Any, config: ModuleConfig, *, client: Any | None = None):
        settings = dict(config.settings)
        self.descriptor = descriptor
        self.timeout_sec = float(settings.get("poll_timeout_sec", 12.0))
        self.verify_ssl = bool(settings.get("verify_ssl", True))
        self.max_stale_sec = int(settings.get("max_stale_sec", 30))
        self.min_poll_interval_sec = int(settings.get("min_poll_interval_sec", 5))
        self.failure_backoff_min_sec = int(settings.get("failure_backoff_min_sec", max(1, self.min_poll_interval_sec)))
        self.failure_backoff_max_sec = int(
            settings.get("failure_backoff_max_sec", max(300, self.failure_backoff_min_sec))
        )
        self.pbat_positive_is_charge = bool(
            settings.get("sign_convention", {}).get("pbat_positive_is_charge", True)
        )
        self.pgrid_positive_is_import = bool(
            settings.get("sign_convention", {}).get("pgrid_positive_is_import", False)
        )
        self.idle_threshold_w = int(settings.get("pbat_idle_threshold_w", 50))
        self.client = client or legacy_control.AlphaEssOpenApiClient(
            app_id=str(settings.get("app_id", "")),
            app_secret=str(settings.get("app_secret", "")),
            timeout_sec=self.timeout_sec,
            verify_ssl=self.verify_ssl,
        )
        self._requested_sys_sn = str(settings.get("sys_sn", ""))
        self._unit_index = int(settings.get("unit_index", 1))
        direct_sys_sn = self._requested_sys_sn.strip()
        self.sys_sn: str | None = None if (not direct_sys_sn or direct_sys_sn.isdigit() or direct_sys_sn == "...") else direct_sys_sn
        self._last_state: BatteryState | None = None
        self._last_fetch_ts = 0.0
        self._last_success_at: datetime | None = None
        self._last_error: str | None = None
        self._last_logged_error: str | None = None
        self._consecutive_failures = 0
        self._failure_started_at: datetime | None = None
        self._next_retry_ts = 0.0

    @classmethod
    def from_config(cls, config: ModuleConfig) -> "AlphaEssBatteryModule":
        return cls(_descriptor("battery", config), config)

    def describe(self):
        return self.descriptor

    def _state_with_age(self, state: BatteryState, now: datetime, *, message: str | None = None) -> BatteryState:
        observed_at = self._last_success_at or now
        age_s = _age_s(now, observed_at)
        ok = state.load_w is not None and age_s <= int(self.max_stale_sec)
        metrics = dict(state.metrics)
        metrics["age_s"] = age_s
        return replace(
            state,
            health=_module_health(
                ok=ok,
                stale=not ok,
                message=message,
                age_s=age_s,
                observed_at=observed_at,
            ),
            metrics=metrics,
        )

    def _resolve_sys_sn(self, sys_sn: str, unit_index: int) -> str:
        s = str(sys_sn or "").strip()
        idx: int | None = None
        if s.isdigit():
            idx = int(s)
        elif s and s != "...":
            return s
        if idx is None and unit_index:
            idx = int(unit_index)
        units = self.client.get_ess_list()
        if idx is None or idx <= 0:
            idx = 1
        if units and 1 <= idx <= len(units):
            unit = units[idx - 1]
            for key in ("sysSn", "syssn", "sn", "serial", "serialNumber"):
                value = unit.get(key)
                if value:
                    return str(value)
        if units:
            unit = units[0]
            for key in ("sysSn", "syssn", "sn", "serial", "serialNumber"):
                value = unit.get(key)
                if value:
                    return str(value)
        raise RuntimeError("Unable to resolve AlphaESS sysSn")

    def _get_resolved_sys_sn(self) -> str:
        if self.sys_sn:
            return self.sys_sn
        self.sys_sn = self._resolve_sys_sn(self._requested_sys_sn, self._unit_index)
        return self.sys_sn

    def poll(self, now: datetime) -> BatteryState:
        now_ts = now.timestamp()
        if self._next_retry_ts > now_ts and self._last_state is not None:
            return self._state_with_age(self._last_state, now, message=self._last_error)
        if self._last_state is not None and (now_ts - self._last_fetch_ts) < float(self.min_poll_interval_sec):
            return self._state_with_age(self._last_state, now, message=self._last_error)
        try:
            sys_sn = self._get_resolved_sys_sn()
            raw = self.client.get_last_power_data(sys_sn)
            pload = legacy_control._to_int_w(legacy_control._ci_get(raw, "pLoad", "pload", "load", "loadPower"))
            pbat = legacy_control._to_int_w(legacy_control._ci_get(raw, "pBat", "pbat", "bat", "battery", "batteryPower"))
            pgrid = legacy_control._to_int_w(legacy_control._ci_get(raw, "pGrid", "pgrid", "grid", "gridPower"))
            soc = legacy_control._to_float(legacy_control._ci_get(raw, "soc", "socPct", "soc_pct", "batSoc", "batterySoc"))
            ppv = legacy_control._to_int_w(legacy_control._ci_get(raw, "pPv", "ppv", "pv", "pvPower"))
            pev = legacy_control._to_int_w(legacy_control._ci_get(raw, "pEv", "pev", "ev", "evPower"))

            pbat_norm = None if pbat is None else (pbat if self.pbat_positive_is_charge else -pbat)
            pgrid_norm = None if pgrid is None else (pgrid if self.pgrid_positive_is_import else -pgrid)

            state = "unknown"
            charge_w = 0
            discharge_w = 0
            if pbat_norm is not None:
                if abs(pbat_norm) < self.idle_threshold_w:
                    state = "idle"
                elif pbat_norm > 0:
                    state = "charging"
                    charge_w = abs(int(pbat_norm))
                else:
                    state = "discharging"
                    discharge_w = abs(int(pbat_norm))

            grid_import_w = 0
            grid_export_w = 0
            if pgrid_norm is not None:
                if pgrid_norm > 0:
                    grid_import_w = int(pgrid_norm)
                elif pgrid_norm < 0:
                    grid_export_w = abs(int(pgrid_norm))

            self._last_error = None
            if self._consecutive_failures > 0:
                outage_sec = None if self._failure_started_at is None else _age_s(now, self._failure_started_at)
                logger.info(
                    "alphaess module=%s recovered sys_sn=%s after_failures=%s outage_s=%s",
                    self.descriptor.module_id,
                    sys_sn,
                    self._consecutive_failures,
                    outage_sec,
                )
                self._last_logged_error = None
            self._consecutive_failures = 0
            self._failure_started_at = None
            self._next_retry_ts = 0.0
            self._last_success_at = now
            self._last_state = BatteryState(
                module_id=self.descriptor.module_id,
                module_type=self.descriptor.module_type,
                enabled=self.descriptor.enabled,
                health=_module_health(ok=pload is not None, stale=False, message=None, age_s=0, observed_at=now),
                soc_pct=soc,
                power_w=pbat_norm,
                charge_w=charge_w,
                discharge_w=discharge_w,
                load_w=pload,
                grid_import_w=grid_import_w,
                grid_export_w=grid_export_w,
                state=state,
                supports_commands=False,
                capabilities=ModuleCapabilities(
                    telemetry=("battery_soc", "battery_power", "site_load", "site_grid", "pv_power"),
                    commands=(),
                    transport="https",
                ),
                telemetry={
                    "site_power_role": "primary",
                    "provides_site_load": True,
                    "provides_site_grid": True,
                    "provides_battery_soc": True,
                },
                metrics={
                    "sys_sn": sys_sn,
                    "pbat_w_raw": pbat,
                    "pgrid_w_raw": pgrid,
                    "pgrid_w": pgrid_norm,
                    "ppv_w": ppv,
                    "pev_w": pev,
                    "age_s": 0,
                },
                raw=dict(raw) if isinstance(raw, dict) else {"raw": raw},
            )
        except Exception as exc:
            self._last_error = str(exc)
            self._consecutive_failures += 1
            if self._failure_started_at is None:
                self._failure_started_at = now
            backoff_sec = min(
                self.failure_backoff_max_sec,
                self.failure_backoff_min_sec * (2 ** max(0, self._consecutive_failures - 1)),
            )
            self._next_retry_ts = now_ts + float(backoff_sec)
            logger.warning(
                "alphaess module=%s poll failed failures=%s retry_in=%ss: %s",
                self.descriptor.module_id,
                self._consecutive_failures,
                backoff_sec,
                self._last_error,
            )
            self._last_logged_error = self._last_error
            if self._last_state is None:
                self._last_state = BatteryState(
                    module_id=self.descriptor.module_id,
                    module_type=self.descriptor.module_type,
                    enabled=self.descriptor.enabled,
                    health=_module_health(ok=False, stale=True, message=self._last_error, age_s=None, observed_at=now),
                    supports_commands=False,
                    capabilities=ModuleCapabilities(
                        telemetry=("battery_soc", "battery_power", "site_load", "site_grid"),
                        commands=(),
                        transport="https",
                    ),
                    telemetry={"site_power_role": "primary"},
                    metrics={"sys_sn": self.sys_sn, "age_s": None},
                    raw=None,
                )
        self._last_fetch_ts = now_ts
        assert self._last_state is not None
        return self._state_with_age(self._last_state, now, message=self._last_error)

    def apply_command(self, command) -> ActuationResult:
        return ActuationResult(
            module_id=self.descriptor.module_id,
            command_type="battery",
            attempted=False,
            success=False,
            error="battery_commands_not_implemented",
        )


_GOODWE_GLOBAL_LOCK = threading.Lock()


class GoodWeInverterModule(InverterModule):
    def __init__(
        self,
        descriptor: Any,
        config: ModuleConfig,
        *,
        modbus: Any | None = None,
        limiter: Any | None = None,
        reader: Any | None = None,
    ):
        settings = dict(config.settings)
        reconnect = dict(settings.get("reconnect", {}))
        mode_settings = dict(settings.get("limit_mode", {}))
        self.descriptor = descriptor
        self.modbus = modbus or legacy_control.GoodWeModbus(
            host=str(settings.get("host", "")),
            unit=int(settings.get("unit", 247)),
            timeout_sec=float(settings.get("timeout_sec", 3.0)),
            retries=int(settings.get("retries", 3)),
            reconnect_on_error=bool(reconnect.get("on_error", True)),
            reconnect_min_backoff_sec=float(reconnect.get("min_backoff_sec", 1.0)),
            reconnect_max_backoff_sec=float(reconnect.get("max_backoff_sec", 30.0)),
        )
        self.limiter = limiter or legacy_control.GoodWePowerLimiter(
            modbus=self.modbus,
            rated_w=int(settings.get("rated_w", 5000)),
            mode=str(mode_settings.get("type", "active_pct")),
            export_switch_reg=int(mode_settings.get("export_switch_reg", 291)),
            export_pct_reg=int(mode_settings.get("export_pct_reg", 292)),
            export_pct10_reg=int(mode_settings.get("export_pct10_reg", 293)),
            active_pct_reg=int(mode_settings.get("active_pct_reg", 256)),
            always_enabled=bool(mode_settings.get("always_enabled", True)),
        )
        self.runtime_profile = str(settings.get("runtime_profile", "auto"))
        self.optional_retry_sec = float(settings.get("runtime_optional_retry_sec", 300.0))
        self.priority = int(settings.get("priority", 100))
        self._reader: Any | None = reader

    @classmethod
    def from_config(cls, config: ModuleConfig) -> "GoodWeInverterModule":
        return cls(_descriptor("inverter", config), config)

    def describe(self):
        return self.descriptor

    def _ensure_connected(self) -> None:
        if self.modbus.client is None:
            if not self.modbus.connect():
                raise RuntimeError("failed to connect to GoodWe Modbus TCP")
        if self._reader is None:
            with _GOODWE_GLOBAL_LOCK:
                old_retry = legacy_control.GOODWE_RUNTIME_OPTIONAL_RETRY_SEC
                old_mode = legacy_control.GOODWE_EXPORT_LIMIT_MODE
                try:
                    legacy_control.GOODWE_RUNTIME_OPTIONAL_RETRY_SEC = self.optional_retry_sec
                    legacy_control.GOODWE_EXPORT_LIMIT_MODE = self.limiter.mode
                    self._reader = legacy_control.GoodWeRuntimeReader(self.modbus, self.runtime_profile)
                finally:
                    legacy_control.GOODWE_RUNTIME_OPTIONAL_RETRY_SEC = old_retry
                    legacy_control.GOODWE_EXPORT_LIMIT_MODE = old_mode

    def poll(self, now: datetime) -> InverterState:
        self._ensure_connected()
        assert self._reader is not None
        with _GOODWE_GLOBAL_LOCK:
            old_retry = legacy_control.GOODWE_RUNTIME_OPTIONAL_RETRY_SEC
            old_mode = legacy_control.GOODWE_EXPORT_LIMIT_MODE
            try:
                legacy_control.GOODWE_RUNTIME_OPTIONAL_RETRY_SEC = self.optional_retry_sec
                legacy_control.GOODWE_EXPORT_LIMIT_MODE = self.limiter.mode
                runtime = self._reader.read()
            finally:
                legacy_control.GOODWE_RUNTIME_OPTIONAL_RETRY_SEC = old_retry
                legacy_control.GOODWE_EXPORT_LIMIT_MODE = old_mode
        current_limit = self.limiter.read_current()
        return InverterState(
            module_id=self.descriptor.module_id,
            module_type=self.descriptor.module_type,
            enabled=self.descriptor.enabled,
            health=_module_health(ok=True, stale=False, age_s=0),
            rated_w=int(self.limiter.rated_w),
            generation_w=runtime.gen_power_w,
            feed_w=runtime.feed_power_w,
            current_limit_pct=current_limit.get("pct"),
            current_limit_enabled=bool(current_limit.get("enabled")) if current_limit.get("enabled") is not None else None,
            available_w=runtime.pv_power_est_w,
            priority=self.priority,
            capabilities=ModuleCapabilities(
                telemetry=("generation_power", "feed_power", "available_generation"),
                commands=("set_generation_limit_pct",),
                transport="modbus_tcp",
            ),
            telemetry={
                "provides_generation_power": True,
                "provides_available_generation": True,
            },
            metrics={
                "pv_est_w": runtime.pv_power_est_w,
                "pwr_limit_fn": runtime.power_limit_fn,
                "meter_ok": runtime.meter_ok,
                "wifi_pct": runtime.wifi,
                "temp_c": runtime.inverter_temp_c,
                "profile": self.runtime_profile,
            },
            raw=runtime.raw,
        )

    def apply_command(self, command) -> ActuationResult:
        try:
            self._ensure_connected()
            self.limiter.set_limit_pct(enabled=bool(command.enabled), pct=int(command.target_pct or 0))
            return ActuationResult(
                module_id=self.descriptor.module_id,
                command_type="inverter",
                attempted=True,
                success=True,
                observed_state={"target_w": int(command.target_w), "target_pct": command.target_pct},
            )
        except Exception as exc:
            return ActuationResult(
                module_id=self.descriptor.module_id,
                command_type="inverter",
                attempted=True,
                success=False,
                error=str(exc),
                observed_state={"target_w": int(command.target_w), "target_pct": command.target_pct},
            )


class JsonEventFileSink(SinkModule):
    def __init__(self, descriptor: Any, config: ModuleConfig):
        self.descriptor = descriptor
        event_dir = str(config.settings.get("event_dir", "export/events"))
        self.exporter = legacy_control.EventExporter(True, event_dir)

    @classmethod
    def from_config(cls, config: ModuleConfig) -> "JsonEventFileSink":
        return cls(_descriptor("sink", config), config)

    def describe(self):
        return self.descriptor

    def emit(self, event) -> None:
        self.exporter.emit(event_to_dict(event))


def _descriptor(role: str, config: ModuleConfig):
    from .interfaces import ModuleDescriptor

    return ModuleDescriptor(
        role=role,
        module_id=config.id,
        module_type=config.type,
        enabled=config.enabled,
        settings=dict(config.settings),
    )
