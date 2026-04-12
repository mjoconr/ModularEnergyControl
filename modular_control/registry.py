from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


class RegistryError(ValueError):
    pass


Factory = Callable[..., Any]


@dataclass(frozen=True)
class RegisteredFactory:
    role: str
    module_type: str
    factory: Factory


class ModuleRegistry:
    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], RegisteredFactory] = {}

    def register(self, role: str, module_type: str, factory: Factory) -> None:
        key = (str(role).strip(), str(module_type).strip())
        if not key[0] or not key[1]:
            raise RegistryError("Both role and module_type are required")
        if key in self._entries:
            raise RegistryError(f"Factory already registered for role={key[0]} type={key[1]}")
        self._entries[key] = RegisteredFactory(role=key[0], module_type=key[1], factory=factory)

    def get(self, role: str, module_type: str) -> Factory:
        key = (str(role).strip(), str(module_type).strip())
        entry = self._entries.get(key)
        if entry is None:
            raise RegistryError(f"No factory registered for role={key[0]} type={key[1]}")
        return entry.factory

    def has(self, role: str, module_type: str) -> bool:
        return (str(role).strip(), str(module_type).strip()) in self._entries

    def list_registered(self) -> tuple[RegisteredFactory, ...]:
        return tuple(sorted(self._entries.values(), key=lambda item: (item.role, item.module_type)))
