from __future__ import annotations

import unittest

from modular_control.allocators import ProportionalCapacityAllocator
from modular_control.config import ModuleConfig
from modular_control.contracts import InverterState, ModuleHealth, PolicyDecision, SiteSnapshot, SiteTotals


def _health(ok: bool = True) -> ModuleHealth:
    return ModuleHealth(ok=ok, stale=not ok, age_s=0)


class AllocatorModuleTest(unittest.TestCase):
    def _allocator(self) -> ProportionalCapacityAllocator:
        return ProportionalCapacityAllocator.from_config(
            ModuleConfig(
                id="allocator-a",
                type="proportional_capacity",
                settings={"rebalance_on_unhealthy": True},
            )
        )

    def test_single_inverter_preserves_single_target(self) -> None:
        allocator = self._allocator()
        snapshot = SiteSnapshot(
            ts_utc=_health().observed_at,
            market=None,
            batteries=(),
            inverters=(
                InverterState(
                    module_id="gw-a",
                    module_type="goodwe_modbus",
                    enabled=True,
                    health=_health(),
                    rated_w=5000,
                ),
            ),
            totals=SiteTotals(),
        )
        decision = PolicyDecision(
            policy_id="policy-a",
            target_site_generation_w=1500,
            export_allowed=False,
            reason="test",
            metadata={"want_enabled": 1},
        )
        plan = allocator.allocate(snapshot, decision, {})
        self.assertEqual(plan.unallocated_w, 0)
        self.assertEqual(len(plan.inverter_allocations), 1)
        self.assertEqual(plan.inverter_allocations[0].target_w, 1500)
        self.assertEqual(plan.inverter_allocations[0].target_pct, 30)

    def test_multiple_inverters_split_by_capacity_and_priority(self) -> None:
        allocator = self._allocator()
        snapshot = SiteSnapshot(
            ts_utc=_health().observed_at,
            market=None,
            batteries=(),
            inverters=(
                InverterState(
                    module_id="gw-a",
                    module_type="goodwe_modbus",
                    enabled=True,
                    health=_health(),
                    rated_w=5000,
                    priority=50,
                ),
                InverterState(
                    module_id="gw-b",
                    module_type="goodwe_modbus",
                    enabled=True,
                    health=_health(),
                    rated_w=2500,
                    priority=200,
                ),
            ),
            totals=SiteTotals(),
        )
        decision = PolicyDecision(
            policy_id="policy-a",
            target_site_generation_w=3000,
            export_allowed=False,
            reason="test",
            metadata={"want_enabled": 1},
        )
        plan = allocator.allocate(snapshot, decision, {})
        allocations = {item.module_id: item.target_w for item in plan.inverter_allocations}
        self.assertEqual(plan.unallocated_w, 0)
        self.assertGreater(allocations["gw-a"], allocations["gw-b"])
        self.assertEqual(sum(allocations.values()), 3000)

    def test_unhealthy_inverter_is_excluded_and_target_is_rebalanced(self) -> None:
        allocator = self._allocator()
        snapshot = SiteSnapshot(
            ts_utc=_health().observed_at,
            market=None,
            batteries=(),
            inverters=(
                InverterState(
                    module_id="gw-a",
                    module_type="goodwe_modbus",
                    enabled=True,
                    health=_health(True),
                    rated_w=5000,
                ),
                InverterState(
                    module_id="gw-b",
                    module_type="goodwe_modbus",
                    enabled=True,
                    health=_health(False),
                    rated_w=5000,
                ),
            ),
            totals=SiteTotals(),
        )
        decision = PolicyDecision(
            policy_id="policy-a",
            target_site_generation_w=2000,
            export_allowed=False,
            reason="test",
            metadata={"want_enabled": 1},
        )
        plan = allocator.allocate(snapshot, decision, {})
        allocations = {item.module_id: item for item in plan.inverter_allocations}
        self.assertEqual(allocations["gw-a"].target_w, 2000)
        self.assertEqual(allocations["gw-b"].target_w, 0)
        self.assertEqual(allocations["gw-b"].reason, "unhealthy")


if __name__ == "__main__":
    unittest.main()
