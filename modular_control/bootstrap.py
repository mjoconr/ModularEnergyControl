from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .builtins import build_builtin_registry, build_builtin_runtime_registry
from .config import AppConfig, ConfigError, ModuleConfig, load_config
from .interfaces import AllocatorModule, BatteryModule, BootstrapModule, InverterModule, MarketModule, PolicyModule, SinkModule
from .registry import ModuleRegistry, RegistryError
from .runtime import ModularController


@dataclass(frozen=True)
class BootstrapRuntime:
    config: AppConfig
    registry: ModuleRegistry
    market: BootstrapModule
    batteries: tuple[BootstrapModule, ...]
    inverters: tuple[BootstrapModule, ...]
    policy: BootstrapModule
    allocator: BootstrapModule
    sinks: tuple[BootstrapModule, ...]
    metadata: dict[str, object] = field(default_factory=dict)


def _instantiate_module(registry: ModuleRegistry, role: str, config: ModuleConfig) -> BootstrapModule:
    try:
        factory = registry.get(role, config.type)
    except RegistryError as exc:
        raise ConfigError(f"Unsupported {role} module type '{config.type}' for module '{config.id}'") from exc

    module = factory(config)
    if not isinstance(module, BootstrapModule):
        raise ConfigError(
            f"Factory for {role} type '{config.type}' returned unsupported instance type '{type(module).__name__}'"
        )
    return module


def _instantiate_any(registry: ModuleRegistry, role: str, config: ModuleConfig):
    try:
        factory = registry.get(role, config.type)
    except RegistryError as exc:
        raise ConfigError(f"Unsupported {role} module type '{config.type}' for module '{config.id}'") from exc
    return factory(config)


def validate_registry_support(config: AppConfig, registry: ModuleRegistry) -> None:
    checks: list[tuple[str, Optional[ModuleConfig]]] = [
        ("market", config.market),
        ("policy", config.policy),
        ("allocator", config.allocator),
    ]
    checks.extend(("battery", mod) for mod in config.batteries)
    checks.extend(("inverter", mod) for mod in config.inverters)
    checks.extend(("sink", mod) for mod in config.sinks)

    for role, module in checks:
        if module is None:
            continue
        if not registry.has(role, module.type):
            raise ConfigError(f"Unsupported {role} module type '{module.type}' for module '{module.id}'")


def bootstrap_runtime(config: AppConfig, registry: Optional[ModuleRegistry] = None) -> BootstrapRuntime:
    effective_registry = registry or build_builtin_registry()
    validate_registry_support(config, effective_registry)

    market = _instantiate_module(effective_registry, "market", config.market)
    batteries = tuple(_instantiate_module(effective_registry, "battery", mod) for mod in config.batteries)
    inverters = tuple(_instantiate_module(effective_registry, "inverter", mod) for mod in config.inverters)
    policy = _instantiate_module(effective_registry, "policy", config.policy)
    allocator = _instantiate_module(effective_registry, "allocator", config.allocator)
    sinks = tuple(_instantiate_module(effective_registry, "sink", mod) for mod in config.sinks)

    enabled_counts = {
        "batteries": sum(1 for item in batteries if item.descriptor.enabled),
        "inverters": sum(1 for item in inverters if item.descriptor.enabled),
        "sinks": sum(1 for item in sinks if item.descriptor.enabled),
    }

    return BootstrapRuntime(
        config=config,
        registry=effective_registry,
        market=market,
        batteries=batteries,
        inverters=inverters,
        policy=policy,
        allocator=allocator,
        sinks=sinks,
        metadata={
            "config_path": str(config.path),
            "site_name": str(config.site.get("name") or ""),
            "enabled_counts": enabled_counts,
        },
    )


def load_runtime(path: str | Path, registry: Optional[ModuleRegistry] = None) -> BootstrapRuntime:
    config = load_config(path)
    return bootstrap_runtime(config=config, registry=registry)


def build_runtime_controller(config: AppConfig, registry: Optional[ModuleRegistry] = None) -> ModularController:
    effective_registry = registry or build_builtin_runtime_registry()
    validate_registry_support(config, effective_registry)

    market = _instantiate_any(effective_registry, "market", config.market)
    batteries = tuple(_instantiate_any(effective_registry, "battery", mod) for mod in config.batteries)
    inverters = tuple(_instantiate_any(effective_registry, "inverter", mod) for mod in config.inverters)
    policy = _instantiate_any(effective_registry, "policy", config.policy)
    allocator = _instantiate_any(effective_registry, "allocator", config.allocator)
    sinks = tuple(_instantiate_any(effective_registry, "sink", mod) for mod in config.sinks)

    if not isinstance(market, MarketModule):
        raise ConfigError(f"Configured market module '{config.market.id}' does not implement MarketModule")
    if not isinstance(policy, PolicyModule):
        raise ConfigError(f"Configured policy module '{config.policy.id}' does not implement PolicyModule")
    if not isinstance(allocator, AllocatorModule):
        raise ConfigError(f"Configured allocator module '{config.allocator.id}' does not implement AllocatorModule")
    if not all(isinstance(item, BatteryModule) for item in batteries):
        raise ConfigError("One or more battery modules do not implement BatteryModule")
    if not all(isinstance(item, InverterModule) for item in inverters):
        raise ConfigError("One or more inverter modules do not implement InverterModule")
    if not all(isinstance(item, SinkModule) for item in sinks):
        raise ConfigError("One or more sink modules do not implement SinkModule")

    return ModularController(
        market=market,
        batteries=batteries,
        inverters=inverters,
        policy=policy,
        allocator=allocator,
        sinks=sinks,
    )


def load_runtime_controller(path: str | Path, registry: Optional[ModuleRegistry] = None) -> ModularController:
    config = load_config(path)
    return build_runtime_controller(config=config, registry=registry)
