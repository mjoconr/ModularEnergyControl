from __future__ import annotations

import os
import tempfile
import unittest

import api_server
import ingest_to_sqlite
import ui_server
from modular_control.event_views import normalize_event_payload


GENERIC_EVENT = {
    "schema": 2,
    "event_id": "evt-1",
    "ts_utc": "2026-04-11T00:00:00Z",
    "ts_epoch_ms": 1712793600000,
    "host": "host-a",
    "loop": 1,
    "site": {
        "ts_utc": "2026-04-11T00:00:00Z",
        "totals": {"load_w": 1200, "generation_w": 2000, "battery_charge_w": 400},
    },
    "modules": {
        "market": {
            "market-a": {
                "module_id": "market-a",
                "module_type": "amber",
                "enabled": True,
                "health": {"ok": True, "stale": False, "age_s": 2, "message": None, "observed_at": "2026-04-11T00:00:00Z"},
                "prices": {
                    "import_c_per_kwh": 30.0,
                    "export_c_per_kwh": 5.0,
                    "price_sign": "customer",
                    "interval_end_utc": "2026-04-11T00:05:00Z",
                    "resolution_min": 5,
                },
                "metrics": {"import_power_w": 100, "feedin_power_w": 50},
                "raw": {"prices": [1], "usage": [2]},
            }
        },
        "batteries": {
            "battery-a": {
                "module_id": "battery-a",
                "module_type": "alphaess_openapi",
                "enabled": True,
                "health": {"ok": True, "stale": False, "age_s": 1, "message": None, "observed_at": "2026-04-11T00:00:00Z"},
                "state": {
                    "soc_pct": 80.0,
                    "power_w": 400,
                    "charge_w": 400,
                    "discharge_w": 0,
                    "load_w": 1200,
                    "grid_import_w": 0,
                    "grid_export_w": 0,
                    "mode": "charging",
                    "supports_commands": False,
                },
                "metrics": {"sys_sn": "SYS123", "pgrid_w": 0, "pgrid_w_raw": 0},
                "raw": {"sample": True},
            }
        },
        "inverters": {
            "inverter-a": {
                "module_id": "inverter-a",
                "module_type": "goodwe_modbus",
                "enabled": True,
                "health": {"ok": True, "stale": False, "age_s": 1, "message": None, "observed_at": "2026-04-11T00:00:00Z"},
                "state": {
                    "rated_w": 5000,
                    "generation_w": 2000,
                    "feed_w": -50,
                    "current_limit_pct": 32,
                    "current_limit_enabled": True,
                    "available_w": 2200,
                    "priority": 100,
                },
                "metrics": {"temp_c": 41.0, "wifi_pct": 88, "meter_ok": 1, "profile": "auto", "pwr_limit_fn": 1},
                "raw": {"profile": "dt"},
            }
        },
    },
    "decision": {
        "policy_id": "policy-a",
        "target_site_generation_w": 1600,
        "export_allowed": False,
        "export_price_threshold_c_per_kwh": 0.0,
        "reason": "export_costly",
        "metadata": {"export_costs": True, "want_pct": 32, "want_enabled": 1},
    },
    "allocation": {
        "allocator_id": "alloc-a",
        "total_target_w": 1600,
        "unallocated_w": 0,
        "inverters": {"inverter-a": {"enabled": True, "target_w": 1600, "target_pct": 32, "reason": "single"}},
        "metadata": {},
    },
    "actuation": {
        "results": [
            {"module_id": "inverter-a", "command_type": "inverter", "attempted": True, "success": True, "error": None}
        ]
    },
}


class EventConsumersTest(unittest.TestCase):
    def test_ingest_extracts_columns_from_generic_event(self) -> None:
        cols, payload = ingest_to_sqlite._extract_columns(dict(GENERIC_EVENT))
        self.assertEqual(cols["event_id"], "evt-1")
        self.assertEqual(cols["export_costs"], 1)
        self.assertEqual(cols["want_pct"], 32)
        self.assertEqual(cols["want_enabled"], 1)
        self.assertIn('"modules"', payload)

    def test_ingest_signature_uses_generic_modules(self) -> None:
        sig = ingest_to_sqlite._event_signature(
            dict(GENERIC_EVENT),
            mode="telemetry",
            watt_step=50,
            price_step=0.001,
            soc_step=0.1,
        )
        self.assertIn('"amber"', sig)
        self.assertIn('"goodwe"', sig)
        self.assertIn('"alpha"', sig)

    def test_api_and_ui_normalize_generic_event_for_legacy_views(self) -> None:
        api_data = normalize_event_payload(dict(GENERIC_EVENT))
        ui_data = normalize_event_payload(dict(GENERIC_EVENT))
        self.assertEqual(api_data["sources"]["amber"]["feedin_c"], 5.0)
        self.assertEqual(api_data["sources"]["alpha"]["soc_pct"], 80.0)
        self.assertEqual(api_data["sources"]["goodwe"]["gen_w"], 2000)
        self.assertEqual(ui_data["decision"]["want_pct"], 32)

    def test_normalization_aggregates_multiple_modules(self) -> None:
        event = dict(GENERIC_EVENT)
        event["modules"] = dict(event["modules"])
        event["modules"]["batteries"] = dict(event["modules"]["batteries"])
        event["modules"]["batteries"]["battery-b"] = {
            "module_id": "battery-b",
            "module_type": "alphaess_openapi",
            "enabled": True,
            "health": {"ok": True, "stale": False, "age_s": 3, "message": None, "observed_at": "2026-04-11T00:00:00Z"},
            "state": {
                "soc_pct": 60.0,
                "power_w": -100,
                "charge_w": 0,
                "discharge_w": 100,
                "load_w": 800,
                "grid_import_w": 200,
                "grid_export_w": 0,
                "mode": "discharging",
                "supports_commands": False,
            },
            "metrics": {"sys_sn": "SYS456", "pgrid_w": 200, "pgrid_w_raw": 200},
            "raw": {"sample": True},
        }
        event["modules"]["inverters"] = dict(event["modules"]["inverters"])
        event["modules"]["inverters"]["inverter-b"] = {
            "module_id": "inverter-b",
            "module_type": "goodwe_modbus",
            "enabled": True,
            "health": {"ok": True, "stale": False, "age_s": 4, "message": None, "observed_at": "2026-04-11T00:00:00Z"},
            "state": {
                "rated_w": 3000,
                "generation_w": 900,
                "feed_w": -25,
                "current_limit_pct": 32,
                "current_limit_enabled": True,
                "available_w": 1000,
                "priority": 150,
            },
            "metrics": {"temp_c": 38.0, "wifi_pct": 72, "meter_ok": 1, "profile": "auto", "pwr_limit_fn": 1},
            "raw": {"profile": "dt"},
        }

        normalized = normalize_event_payload(event)
        self.assertEqual(normalized["sources"]["alpha"]["pload_w"], 2000)
        self.assertEqual(normalized["sources"]["alpha"]["pbat_w"], 300)
        self.assertEqual(normalized["sources"]["alpha"]["pgrid_w"], 200)
        self.assertEqual(normalized["sources"]["alpha"]["batt_state"], "mixed")
        self.assertEqual(normalized["sources"]["goodwe"]["gen_w"], 2900)
        self.assertEqual(normalized["sources"]["goodwe"]["feed_w"], -75)
        self.assertEqual(normalized["sources"]["goodwe"]["pv_est_w"], 3200)

    def test_ui_rejects_html_served_as_vendor_javascript(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "react-dom.production.min.js")
            with open(path, "wb") as f:
                f.write(b"<!doctype html><html><body>not js</body></html>")
            response = ui_server._serve_static_file(path, "application/javascript; charset=utf-8")
            self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
