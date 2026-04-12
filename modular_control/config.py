from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)(?::-(.*?))?\}")


class ConfigError(ValueError):
    pass


def _parse_bool(value: Any, *, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "y", "on"}:
            return True
        if normalized in {"0", "false", "no", "n", "off", ""}:
            return False
    raise ConfigError(f"'{field_name}' must be a boolean")


@dataclass(frozen=True)
class ModuleConfig:
    id: str
    type: str
    enabled: bool = True
    settings: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AppConfig:
    path: Path
    site: dict[str, Any]
    market: Optional[ModuleConfig]
    batteries: tuple[ModuleConfig, ...]
    inverters: tuple[ModuleConfig, ...]
    policy: ModuleConfig
    allocator: ModuleConfig
    sinks: tuple[ModuleConfig, ...]
    api: dict[str, Any] = field(default_factory=dict)
    ui: dict[str, Any] = field(default_factory=dict)


def _resolve_env_placeholders(value: Any) -> Any:
    if isinstance(value, str):
        def repl(match: re.Match[str]) -> str:
            key = match.group(1)
            default = match.group(2)
            current = os.getenv(key)
            if current is not None:
                return current
            if default is not None:
                return default
            raise ConfigError(f"Missing required environment variable: {key}")

        return ENV_PATTERN.sub(repl, value)
    if isinstance(value, list):
        return [_resolve_env_placeholders(v) for v in value]
    if isinstance(value, dict):
        return {k: _resolve_env_placeholders(v) for k, v in value.items()}
    return value


def _load_yaml(path: Path) -> dict[str, Any]:
    try:
        import yaml
    except ModuleNotFoundError as exc:
        raise ConfigError("PyYAML is required to load YAML config files") from exc

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"Config file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigError("Top-level config must be a mapping")
    return _resolve_env_placeholders(data)


def _require_mapping(raw: Any, name: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ConfigError(f"'{name}' must be a mapping")
    return dict(raw)


def _module_from_mapping(raw: Any, section_name: str) -> ModuleConfig:
    data = _require_mapping(raw, section_name)
    module_id = str(data.get("id") or "").strip()
    module_type = str(data.get("type") or "").strip()
    if not module_id:
        raise ConfigError(f"'{section_name}.id' is required")
    if not module_type:
        raise ConfigError(f"'{section_name}.type' is required")
    enabled = _parse_bool(data.get("enabled", True), field_name=f"{section_name}.enabled")
    settings = {k: v for k, v in data.items() if k not in {"id", "type", "enabled"}}
    return ModuleConfig(id=module_id, type=module_type, enabled=enabled, settings=settings)


def _module_list_from_mapping(raw: Any, section_name: str) -> tuple[ModuleConfig, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"'{section_name}' must be a list")
    items = tuple(_module_from_mapping(item, f"{section_name}[{idx}]") for idx, item in enumerate(raw))
    ids = [item.id for item in items]
    if len(ids) != len(set(ids)):
        raise ConfigError(f"'{section_name}' contains duplicate ids")
    return items


def load_config(path: str | os.PathLike[str]) -> AppConfig:
    config_path = Path(path).expanduser().resolve()
    raw = _load_yaml(config_path)

    allowed_sections = {"site", "market", "batteries", "inverters", "policy", "allocator", "sinks", "api", "ui"}
    unknown_sections = sorted(set(raw.keys()) - allowed_sections)
    if unknown_sections:
        raise ConfigError(f"Unknown top-level sections: {', '.join(unknown_sections)}")

    site = _require_mapping(raw.get("site", {}), "site")
    policy = _module_from_mapping(raw.get("policy"), "policy")
    allocator = _module_from_mapping(raw.get("allocator"), "allocator")
    market = None if raw.get("market") is None else _module_from_mapping(raw.get("market"), "market")
    batteries = _module_list_from_mapping(raw.get("batteries", []), "batteries")
    inverters = _module_list_from_mapping(raw.get("inverters", []), "inverters")
    sinks = _module_list_from_mapping(raw.get("sinks", []), "sinks")
    api = _require_mapping(raw.get("api", {}), "api")
    ui = _require_mapping(raw.get("ui", {}), "ui")

    if market is None:
        raise ConfigError("'market' section is required for v1")
    if not market.enabled:
        raise ConfigError("The active 'market' module must be enabled")
    if not inverters:
        raise ConfigError("At least one inverter module is required")
    if not any(mod.enabled for mod in inverters):
        raise ConfigError("At least one inverter must be enabled")

    seen_ids = {market.id, policy.id, allocator.id}
    for section_name, items in (("batteries", batteries), ("inverters", inverters), ("sinks", sinks)):
        for item in items:
            if item.id in seen_ids:
                raise ConfigError(f"Duplicate module id '{item.id}' found in '{section_name}'")
            seen_ids.add(item.id)

    return AppConfig(
        path=config_path,
        site=site,
        market=market,
        batteries=batteries,
        inverters=inverters,
        policy=policy,
        allocator=allocator,
        sinks=sinks,
        api=api,
        ui=ui,
    )
