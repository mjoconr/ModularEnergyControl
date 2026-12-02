from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

__all__ = [
    "ActuationResult",
    "AllocationPlan",
    "AlphaEssBatteryModule",
    "AlphaEssSmile5BatteryModule",
    "AppConfig",
    "AmberMarketModule",
    "BatteryCommand",
    "BatteryState",
    "BootstrapModule",
    "BootstrapRuntime",
    "ConfigError",
    "CONTROL_EVENT_SCHEMA_VERSION",
    "ControlEvent",
    "GoodWeInverterModule",
    "InverterAllocation",
    "InverterCommand",
    "InverterState",
    "JsonEventFileSink",
    "MarketSignal",
    "ModuleDescriptor",
    "ModuleHealth",
    "ModuleCapabilities",
    "ModuleRegistry",
    "ModuleRuntimeData",
    "ModularController",
    "PolicyDecision",
    "RegistryError",
    "RuntimeState",
    "SiteSnapshot",
    "SiteTotals",
    "bootstrap_runtime",
    "build_builtin_registry",
    "build_builtin_runtime_registry",
    "build_runtime_controller",
    "build_site_totals",
    "event_to_dict",
    "load_config",
    "load_runtime",
    "load_runtime_controller",
    "validate_registry_support",
]

_EXPORTS = {
    "BootstrapRuntime": (".bootstrap", "BootstrapRuntime"),
    "bootstrap_runtime": (".bootstrap", "bootstrap_runtime"),
    "build_runtime_controller": (".bootstrap", "build_runtime_controller"),
    "load_runtime": (".bootstrap", "load_runtime"),
    "load_runtime_controller": (".bootstrap", "load_runtime_controller"),
    "validate_registry_support": (".bootstrap", "validate_registry_support"),
    "build_builtin_registry": (".builtins", "build_builtin_registry"),
    "build_builtin_runtime_registry": (".builtins", "build_builtin_runtime_registry"),
    "AppConfig": (".config", "AppConfig"),
    "ConfigError": (".config", "ConfigError"),
    "load_config": (".config", "load_config"),
    "ActuationResult": (".contracts", "ActuationResult"),
    "AllocationPlan": (".contracts", "AllocationPlan"),
    "ModuleCapabilities": (".contracts", "ModuleCapabilities"),
    "BatteryCommand": (".contracts", "BatteryCommand"),
    "BatteryState": (".contracts", "BatteryState"),
    "ControlEvent": (".contracts", "ControlEvent"),
    "InverterAllocation": (".contracts", "InverterAllocation"),
    "InverterCommand": (".contracts", "InverterCommand"),
    "InverterState": (".contracts", "InverterState"),
    "MarketSignal": (".contracts", "MarketSignal"),
    "ModuleHealth": (".contracts", "ModuleHealth"),
    "ModuleRuntimeData": (".contracts", "ModuleRuntimeData"),
    "PolicyDecision": (".contracts", "PolicyDecision"),
    "SiteSnapshot": (".contracts", "SiteSnapshot"),
    "SiteTotals": (".contracts", "SiteTotals"),
    "CONTROL_EVENT_SCHEMA_VERSION": (".events", "CONTROL_EVENT_SCHEMA_VERSION"),
    "event_to_dict": (".events", "event_to_dict"),
    "BootstrapModule": (".interfaces", "BootstrapModule"),
    "ModuleDescriptor": (".interfaces", "ModuleDescriptor"),
    "ModuleRegistry": (".registry", "ModuleRegistry"),
    "RegistryError": (".registry", "RegistryError"),
    "ModularController": (".runtime", "ModularController"),
    "RuntimeState": (".runtime", "RuntimeState"),
    "build_site_totals": (".runtime", "build_site_totals"),
    "AlphaEssBatteryModule": (".legacy_runtime_modules", "AlphaEssBatteryModule"),
    "AlphaEssSmile5BatteryModule": (".alphaess_modbus", "AlphaEssSmile5BatteryModule"),
    "AmberMarketModule": (".legacy_runtime_modules", "AmberMarketModule"),
    "GoodWeInverterModule": (".legacy_runtime_modules", "GoodWeInverterModule"),
    "JsonEventFileSink": (".legacy_runtime_modules", "JsonEventFileSink"),
}


def __getattr__(name: str):
    if name not in _EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = _EXPORTS[name]
    module = import_module(module_name, __name__)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


if TYPE_CHECKING:
    from .bootstrap import (
        BootstrapRuntime,
        bootstrap_runtime,
        build_runtime_controller,
        load_runtime,
        load_runtime_controller,
        validate_registry_support,
    )
    from .builtins import build_builtin_registry, build_builtin_runtime_registry
    from .config import AppConfig, ConfigError, load_config
    from .contracts import (
        ActuationResult,
        AllocationPlan,
        BatteryCommand,
        BatteryState,
        ControlEvent,
        InverterAllocation,
        InverterCommand,
        InverterState,
        MarketSignal,
        ModuleCapabilities,
        ModuleHealth,
        ModuleRuntimeData,
        PolicyDecision,
        SiteSnapshot,
        SiteTotals,
    )
    from .events import CONTROL_EVENT_SCHEMA_VERSION, event_to_dict
    from .interfaces import BootstrapModule, ModuleDescriptor
    from .legacy_runtime_modules import (
        AlphaEssBatteryModule,
        AmberMarketModule,
        GoodWeInverterModule,
        JsonEventFileSink,
    )
    from .alphaess_modbus import AlphaEssSmile5BatteryModule
    from .registry import ModuleRegistry, RegistryError
    from .runtime import ModularController, RuntimeState, build_site_totals
