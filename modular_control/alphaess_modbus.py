from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .config import ModuleConfig
from .contracts import ActuationResult, BatteryState, ModuleCapabilities, ModuleHealth
from .interfaces import BatteryModule
from .modbus_transport import ModbusTransport, ModbusTransportConfig


logger = logging.getLogger("modular_control.alphaess_modbus")


def _module_health(
    ok: bool,
    *,
    stale: bool = False,
    message: str | None = None,
    age_s: int | None = None,
    observed_at: datetime | None = None,
) -> ModuleHealth:
    return ModuleHealth(ok=ok, stale=stale, message=message, age_s=age_s, observed_at=observed_at or datetime.now(timezone.utc))


def _decode_u16(registers: list[int], offset: int, scale: float = 1.0) -> float | int | None:
    if offset < 0 or offset >= len(registers):
        return None
    value = int(registers[offset])
    if scale == 1.0:
        return value
    return float(value) / float(scale)


def _decode_i16(registers: list[int], offset: int, scale: float = 1.0) -> float | int | None:
    if offset < 0 or offset >= len(registers):
        return None
    value = int(registers[offset])
    if value >= 0x8000:
        value -= 0x10000
    if scale == 1.0:
        return value
    return float(value) / float(scale)


@dataclass(frozen=True)
class RegisterField:
    name: str
    address: int
    width: int = 1
    signed: bool = False
    scale: float = 1.0


DEFAULT_SMILE5_FIELDS: tuple[RegisterField, ...] = (
    # Canonical source: docs/AlphaESS_Registers.csv
    # AlphaESS / Alpha2MQTT naming:
    # - REG_GRID_METER_R_TOTAL_ACTIVE_POWER_1: +import, -export
    RegisterField("grid_power_w", 33, width=2, signed=True, scale=1.0),
    RegisterField("battery_voltage_v", 256, width=1, signed=False, scale=10.0),  # REG_BATTERY_HOME_R_VOLTAGE
    RegisterField("battery_current_a", 257, width=1, signed=True, scale=10.0),   # REG_BATTERY_HOME_R_CURRENT
    RegisterField("soc_pct", 258, width=1, signed=False, scale=10.0),             # REG_BATTERY_HOME_R_SOC
    RegisterField("battery_capacity_kwh", 281, width=1, signed=False, scale=10.0),  # REG_BATTERY_HOME_R_BATTERY_CAPACITY
    # REG_BATTERY_HOME_R_BATTERY_POWER: -charge, +discharge
    RegisterField("battery_power_raw_w", 294, width=1, signed=True, scale=1.0),
    # REG_INVERTER_HOME_R_POWER_TOTAL_1
    RegisterField("pv_power_w", 1036, width=2, signed=True, scale=1.0),
)


class AlphaEssSmile5BatteryModule(BatteryModule):
    def __init__(
        self,
        descriptor: Any,
        config: ModuleConfig,
        *,
        transport: ModbusTransport | None = None,
    ) -> None:
        settings = dict(config.settings)
        regmap = dict(settings.get("register_map", {}))
        transport_settings = dict(settings.get("transport", {}))
        transport_type = str(transport_settings.get("type") or settings.get("transport_type") or "tcp").strip().lower()
        self.descriptor = descriptor
        self.max_stale_sec = int(settings.get("max_stale_sec", 30))
        self.idle_threshold_w = int(settings.get("battery_idle_threshold_w", settings.get("pbat_idle_threshold_w", 50)))
        self._fields = self._build_fields(regmap)
        self.transport_name = transport_type
        self.transport = transport or ModbusTransport(
            ModbusTransportConfig(
                transport=transport_type,
                unit=int(transport_settings.get("unit", settings.get("unit", 1))),
                timeout_sec=float(transport_settings.get("timeout_sec", settings.get("timeout_sec", 3.0))),
                host=transport_settings.get("host", settings.get("host")),
                port=int(transport_settings.get("port", settings.get("port", 502))),
                serial_port=transport_settings.get("serial_port", settings.get("serial_port")),
                baudrate=int(transport_settings.get("baudrate", settings.get("baudrate", 9600))),
                parity=str(transport_settings.get("parity", settings.get("parity", "N"))),
                stopbits=int(transport_settings.get("stopbits", settings.get("stopbits", 1))),
                bytesize=int(transport_settings.get("bytesize", settings.get("bytesize", 8))),
                )
        )
        self._last_state: BatteryState | None = None
        self._last_success_at: datetime | None = None
        self.register_source = str(settings.get("register_source", "docs/AlphaESS_Registers.csv"))

    @classmethod
    def from_config(cls, config: ModuleConfig) -> "AlphaEssSmile5BatteryModule":
        from .legacy_runtime_modules import _descriptor

        return cls(_descriptor("battery", config), config)

    def describe(self):
        return self.descriptor

    @staticmethod
    def _build_fields(regmap: dict[str, Any]) -> dict[str, RegisterField]:
        configured = regmap.get("fields")
        if not isinstance(configured, dict):
            return {field.name: field for field in DEFAULT_SMILE5_FIELDS}
        fields: dict[str, RegisterField] = {}
        for default in DEFAULT_SMILE5_FIELDS:
            raw = configured.get(default.name, {})
            if not isinstance(raw, dict):
                raw = {}
            fields[default.name] = RegisterField(
                name=default.name,
                address=int(raw.get("address", default.address)),
                width=int(raw.get("width", default.width)),
                signed=bool(raw.get("signed", default.signed)),
                scale=float(raw.get("scale", default.scale)),
            )
        return fields

    def _extract_value(self, registers: list[int], field_name: str):
        field = self._fields[field_name]
        if field.width == 2:
            value = (int(registers[0]) << 16) | int(registers[1])
            if field.signed and value >= 0x80000000:
                value -= 0x100000000
            if field.scale == 1.0:
                return int(value)
            return float(value) / float(field.scale)
        if field.signed:
            return _decode_i16(registers, 0, scale=field.scale)
        return _decode_u16(registers, 0, scale=field.scale)

    def _read_field(self, field_name: str):
        field = self._fields[field_name]
        if field.width == 2:
            registers = self.transport.read_holding_registers(field.address, 2)
        else:
            registers = [self.transport.read_register(field.address)]
        return self._extract_value(registers, field_name)

    def poll(self, now: datetime) -> BatteryState:
        try:
            grid_power_w = self._read_field("grid_power_w")
            battery_voltage_v = self._read_field("battery_voltage_v")
            battery_current_a = self._read_field("battery_current_a")
            soc_pct = self._read_field("soc_pct")
            battery_capacity_kwh = self._read_field("battery_capacity_kwh")
            battery_power_raw_w = self._read_field("battery_power_raw_w")
            pv_power_w = self._read_field("pv_power_w")

            # Normalize to project convention: +charge, -discharge.
            power_w = None if battery_power_raw_w is None else -int(round(float(battery_power_raw_w)))
            load_w = None
            # Match the Alpha2MQTT example derivation: load = pv + grid + battery_raw.
            if pv_power_w is not None and grid_power_w is not None and battery_power_raw_w is not None:
                load_w = int(round(float(pv_power_w) + float(grid_power_w) + float(battery_power_raw_w)))
            charge_w = 0
            discharge_w = 0
            mode = "unknown"
            if power_w is not None:
                if abs(power_w) < self.idle_threshold_w:
                    mode = "idle"
                elif power_w > 0:
                    mode = "charging"
                    charge_w = abs(int(power_w))
                else:
                    mode = "discharging"
                    discharge_w = abs(int(power_w))

            grid_import_w = 0
            grid_export_w = 0
            if grid_power_w is not None:
                grid_power_int = int(round(float(grid_power_w)))
                if grid_power_int > 0:
                    grid_import_w = grid_power_int
                elif grid_power_int < 0:
                    grid_export_w = abs(grid_power_int)

            self._last_success_at = now
            self._last_state = BatteryState(
                module_id=self.descriptor.module_id,
                module_type=self.descriptor.module_type,
                enabled=self.descriptor.enabled,
                health=_module_health(ok=load_w is not None, age_s=0, observed_at=now),
                capacity_wh=None if battery_capacity_kwh is None else int(round(float(battery_capacity_kwh) * 1000.0)),
                soc_pct=None if soc_pct is None else float(soc_pct),
                power_w=power_w,
                charge_w=charge_w,
                discharge_w=discharge_w,
                load_w=None if load_w is None else int(round(float(load_w))),
                grid_import_w=grid_import_w,
                grid_export_w=grid_export_w,
                state=mode,
                supports_commands=False,
                capabilities=ModuleCapabilities(
                    telemetry=("battery_soc", "battery_power", "site_load", "site_grid", "pv_power"),
                    commands=(),
                    transport=self.transport_name,
                ),
                telemetry={
                    "site_power_role": "primary",
                    "provides_site_load": True,
                    "provides_site_grid": True,
                    "provides_battery_soc": True,
                },
                metrics={
                    "grid_power_w": None if grid_power_w is None else int(round(float(grid_power_w))),
                    "pv_power_w": None if pv_power_w is None else int(round(float(pv_power_w))),
                    "battery_voltage_v": None if battery_voltage_v is None else float(battery_voltage_v),
                    "battery_current_a": None if battery_current_a is None else float(battery_current_a),
                    "battery_power_raw_w": None if battery_power_raw_w is None else int(round(float(battery_power_raw_w))),
                    "alphaess_battery_power_w": None if battery_power_raw_w is None else int(round(float(battery_power_raw_w))),
                    "derived_load_w": None if load_w is None else int(round(float(load_w))),
                    "sign_convention": {
                        "grid_power_positive_is_import": True,
                        "battery_power_positive_is_discharge": True,
                        "normalized_battery_power_positive_is_charge": True,
                    },
                    "register_source": self.register_source,
                    "age_s": 0,
                },
                raw={
                    "registers": {
                        name: {
                            "address": field.address,
                            "width": field.width,
                        }
                        for name, field in self._fields.items()
                    }
                },
            )
        except Exception as exc:
            logger.warning("alphaess_smile5_modbus module=%s poll failed: %s", self.descriptor.module_id, exc)
            if self._last_state is None:
                self._last_state = BatteryState(
                    module_id=self.descriptor.module_id,
                    module_type=self.descriptor.module_type,
                    enabled=self.descriptor.enabled,
                    health=_module_health(ok=False, stale=True, message=str(exc), observed_at=now),
                    supports_commands=False,
                    capabilities=ModuleCapabilities(
                        telemetry=("battery_soc", "battery_power", "site_load", "site_grid"),
                        commands=(),
                        transport=self.transport_name,
                    ),
                    telemetry={"site_power_role": "primary"},
                    metrics={"age_s": None},
                    raw=None,
                )
            return self._state_with_age(self._last_state, now, message=str(exc))
        return self._state_with_age(self._last_state, now, message=None)

    def _state_with_age(self, state: BatteryState, now: datetime, *, message: str | None) -> BatteryState:
        observed_at = self._last_success_at or state.health.observed_at or now
        age_s = max(0, int((now - observed_at).total_seconds()))
        ok = state.load_w is not None and age_s <= int(self.max_stale_sec)
        metrics = dict(state.metrics)
        metrics["age_s"] = age_s
        return BatteryState(
            module_id=state.module_id,
            module_type=state.module_type,
            enabled=state.enabled,
            health=_module_health(ok=ok, stale=not ok, message=message, age_s=age_s, observed_at=observed_at),
            capacity_wh=state.capacity_wh,
            soc_pct=state.soc_pct,
            power_w=state.power_w,
            charge_w=state.charge_w,
            discharge_w=state.discharge_w,
            load_w=state.load_w,
            grid_import_w=state.grid_import_w,
            grid_export_w=state.grid_export_w,
            state=state.state,
            supports_commands=state.supports_commands,
            capabilities=state.capabilities,
            telemetry=dict(state.telemetry),
            metrics=metrics,
            raw=state.raw,
        )

    def apply_command(self, command) -> ActuationResult:
        return ActuationResult(
            module_id=self.descriptor.module_id,
            command_type="battery",
            attempted=False,
            success=False,
            error="battery_commands_not_implemented",
        )
