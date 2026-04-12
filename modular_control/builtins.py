from __future__ import annotations

from .config import ModuleConfig
from .alphaess_modbus import AlphaEssSmile5BatteryModule
from .allocators import ProportionalCapacityAllocator
from .interfaces import BootstrapModule
from .legacy_runtime_modules import (
    AlphaEssBatteryModule,
    AmberMarketModule,
    GoodWeInverterModule,
    JsonEventFileSink,
)
from .policies import SiteExportCostGuardPolicy
from .registry import ModuleRegistry


def _bootstrap_module_factory(role: str):
    def factory(config: ModuleConfig) -> BootstrapModule:
        return BootstrapModule.from_config(role=role, config=config)

    return factory


def build_builtin_registry() -> ModuleRegistry:
    registry = ModuleRegistry()

    registry.register("market", "amber", _bootstrap_module_factory("market"))

    registry.register("battery", "alphaess_openapi", _bootstrap_module_factory("battery"))
    registry.register("battery", "alphaess_smile5_modbus", _bootstrap_module_factory("battery"))

    registry.register("inverter", "goodwe_modbus", _bootstrap_module_factory("inverter"))

    registry.register("policy", "site_export_cost_guard", _bootstrap_module_factory("policy"))

    registry.register("allocator", "proportional_capacity", _bootstrap_module_factory("allocator"))

    registry.register("sink", "json_event_file", _bootstrap_module_factory("sink"))

    return registry


def build_builtin_runtime_registry() -> ModuleRegistry:
    registry = ModuleRegistry()

    registry.register("market", "amber", AmberMarketModule.from_config)
    registry.register("battery", "alphaess_openapi", AlphaEssBatteryModule.from_config)
    registry.register("battery", "alphaess_smile5_modbus", AlphaEssSmile5BatteryModule.from_config)
    registry.register("inverter", "goodwe_modbus", GoodWeInverterModule.from_config)
    registry.register("policy", "site_export_cost_guard", SiteExportCostGuardPolicy.from_config)
    registry.register("allocator", "proportional_capacity", ProportionalCapacityAllocator.from_config)
    registry.register("sink", "json_event_file", JsonEventFileSink.from_config)

    return registry
