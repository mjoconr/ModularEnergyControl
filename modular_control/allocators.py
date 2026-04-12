from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .config import ModuleConfig
from .contracts import AllocationPlan, InverterAllocation, SiteSnapshot
from .interfaces import AllocatorModule, ModuleDescriptor


def _pct_from_watts(target_w: int, rated_w: int) -> int:
    if rated_w <= 0:
        return 0
    pct = int(round((float(target_w) / float(rated_w)) * 100.0))
    if pct < 0:
        return 0
    if pct > 100:
        return 100
    return pct


@dataclass
class ProportionalCapacityAllocator(AllocatorModule):
    descriptor: ModuleDescriptor
    settings: dict[str, Any]

    @classmethod
    def from_config(cls, config: ModuleConfig) -> "ProportionalCapacityAllocator":
        return cls(
            descriptor=ModuleDescriptor(
                role="allocator",
                module_id=config.id,
                module_type=config.type,
                enabled=config.enabled,
                settings=dict(config.settings),
            ),
            settings=dict(config.settings),
        )

    def describe(self) -> ModuleDescriptor:
        return self.descriptor

    def allocate(self, snapshot: SiteSnapshot, decision, state: dict[str, Any]) -> AllocationPlan:
        target_w = max(0, int(decision.target_site_generation_w))
        rebalance_on_unhealthy = bool(self.settings.get("rebalance_on_unhealthy", True))

        eligible = []
        excluded = []
        for inverter in snapshot.inverters:
            if not inverter.enabled:
                excluded.append((inverter, "disabled"))
                continue
            if rebalance_on_unhealthy and not inverter.health.ok:
                excluded.append((inverter, "unhealthy"))
                continue
            capacity = max(0, int(inverter.rated_w))
            if capacity <= 0:
                excluded.append((inverter, "no_capacity"))
                continue
            priority = int(inverter.priority)
            weight = max(1, 1000 - priority)
            weighted_capacity = capacity * weight
            eligible.append((inverter, capacity, weight, weighted_capacity))

        if not eligible:
            return AllocationPlan(
                allocator_id=self.descriptor.module_id,
                total_target_w=target_w,
                inverter_allocations=tuple(
                    InverterAllocation(
                        module_id=inverter.module_id,
                        enabled=False,
                        target_w=0,
                        target_pct=0,
                        reason=reason,
                    )
                    for inverter, reason in excluded
                ),
                unallocated_w=target_w,
                metadata={"eligible_count": 0, "excluded": {item.module_id: reason for item, reason in excluded}},
            )

        total_weighted_capacity = sum(item[3] for item in eligible)
        raw_shares: list[tuple[Any, int, int, float]] = []
        for inverter, capacity, _priority_weight, weighted_capacity in eligible:
            share = 0.0 if total_weighted_capacity <= 0 else (float(target_w) * float(weighted_capacity) / float(total_weighted_capacity))
            raw_shares.append((inverter, capacity, weighted_capacity, share))

        allocations_by_id: dict[str, int] = {}
        used_w = 0
        remainder_order: list[tuple[float, str]] = []
        for inverter, capacity, weighted_capacity, share in raw_shares:
            floor_w = min(capacity, max(0, int(share)))
            allocations_by_id[inverter.module_id] = floor_w
            used_w += floor_w
            remainder_order.append((share - float(floor_w), inverter.module_id))

        remaining = max(0, target_w - used_w)
        remainder_order.sort(key=lambda item: (-item[0], item[1]))
        while remaining > 0 and remainder_order:
            advanced = False
            for _, module_id in remainder_order:
                inverter = next(item[0] for item in raw_shares if item[0].module_id == module_id)
                capacity = next(item[1] for item in raw_shares if item[0].module_id == module_id)
                current = allocations_by_id[module_id]
                if current >= capacity:
                    continue
                allocations_by_id[module_id] = current + 1
                remaining -= 1
                advanced = True
                if remaining <= 0:
                    break
            if not advanced:
                break

        allocations: list[InverterAllocation] = []
        for inverter, capacity, _weighted_capacity, _share in raw_shares:
            target = allocations_by_id[inverter.module_id]
            allocations.append(
                InverterAllocation(
                    module_id=inverter.module_id,
                    enabled=target > 0 or bool(decision.metadata.get("want_enabled", 1)),
                    target_w=target,
                    target_pct=_pct_from_watts(target, capacity),
                    reason="proportional_capacity",
                    metadata={"rated_w": capacity, "priority": inverter.priority},
                )
            )

        for inverter, reason in excluded:
            allocations.append(
                InverterAllocation(
                    module_id=inverter.module_id,
                    enabled=False,
                    target_w=0,
                    target_pct=0,
                    reason=reason,
                )
            )

        allocated_total = sum(item.target_w for item in allocations if item.target_w > 0)
        state["last_allocated_total_w"] = allocated_total
        return AllocationPlan(
            allocator_id=self.descriptor.module_id,
            total_target_w=target_w,
            inverter_allocations=tuple(allocations),
            unallocated_w=max(0, target_w - allocated_total),
            metadata={
                "eligible_count": len(eligible),
                "allocated_total_w": allocated_total,
            },
        )
