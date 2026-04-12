#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import control as legacy_control


def _load_env_file(path: str | None) -> None:
    if not path:
        return
    env_path = Path(path).expanduser()
    if not env_path.exists():
        raise FileNotFoundError(f"env file not found: {env_path}")
    for line in env_path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        if raw.lower().startswith("export "):
            raw = raw[7:].strip()
        if "=" not in raw:
            continue
        key, value = raw.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _env(name: str, default: str = "") -> str:
    value = os.getenv(name)
    return default if value is None else value


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _resolve_sys_sn(client: legacy_control.AlphaEssOpenApiClient, explicit_sys_sn: str, unit_index: int) -> str:
    sys_sn = str(explicit_sys_sn or "").strip()
    if sys_sn and not sys_sn.isdigit():
        return sys_sn

    selected_index = int(sys_sn) if sys_sn.isdigit() else int(unit_index or 1)
    units = client.get_ess_list()
    if not units:
        raise RuntimeError("AlphaESS account returned no sites")
    if selected_index <= 0:
        selected_index = 1
    chosen = units[selected_index - 1] if selected_index <= len(units) else units[0]
    for key in ("sysSn", "syssn", "sn", "serial", "serialNumber"):
        value = chosen.get(key)
        if value:
            return str(value)
    raise RuntimeError("Unable to resolve sysSn from AlphaESS site list")


def _summarize_last_power(raw: dict[str, Any]) -> dict[str, Any]:
    pload = legacy_control._to_int_w(legacy_control._ci_get(raw, "pLoad", "pload", "load", "loadPower"))
    pbat = legacy_control._to_int_w(legacy_control._ci_get(raw, "pBat", "pbat", "bat", "battery", "batteryPower"))
    pgrid = legacy_control._to_int_w(legacy_control._ci_get(raw, "pGrid", "pgrid", "grid", "gridPower"))
    ppv = legacy_control._to_int_w(legacy_control._ci_get(raw, "pPv", "ppv", "pv", "pvPower"))
    pev = legacy_control._to_int_w(legacy_control._ci_get(raw, "pEv", "pev", "ev", "evPower"))
    soc = legacy_control._to_float(
        legacy_control._ci_get(raw, "soc", "socPct", "soc_pct", "batSoc", "batterySoc")
    )
    return {
        "load_w": pload,
        "battery_w_raw": pbat,
        "grid_w_raw": pgrid,
        "pv_w_raw": ppv,
        "ev_w_raw": pev,
        "soc_pct": soc,
    }


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False))


def _build_client(args: argparse.Namespace) -> legacy_control.AlphaEssOpenApiClient:
    return legacy_control.AlphaEssOpenApiClient(
        app_id=str(args.app_id or _env("ALPHAESS_APP_ID", "")),
        app_secret=str(args.app_secret or _env("ALPHAESS_APP_SECRET", "")),
        timeout_sec=float(args.timeout),
        verify_ssl=bool(args.verify_ssl),
        base_url=str(args.base_url),
    )


def _cmd_list_sites(args: argparse.Namespace) -> int:
    client = _build_client(args)
    units = client.get_ess_list()
    if args.json:
        _print_json(units)
        return 0

    if not units:
        print("[warn] no AlphaESS sites returned")
        return 0

    for idx, unit in enumerate(units, start=1):
        sys_sn = unit.get("sysSn") or unit.get("syssn") or unit.get("sn") or unit.get("serial") or unit.get("serialNumber")
        name = unit.get("systemName") or unit.get("name") or unit.get("stationName") or "-"
        status = unit.get("status") or unit.get("online") or "-"
        print(f"[{idx}] sysSn={sys_sn} name={name} status={status}")
    return 0


def _cmd_last_power(args: argparse.Namespace) -> int:
    client = _build_client(args)
    sys_sn = _resolve_sys_sn(client, args.sys_sn or _env("ALPHAESS_SYS_SN", ""), int(args.unit_index))
    raw = client.get_last_power_data(sys_sn)
    summary = _summarize_last_power(raw)

    if args.json:
        _print_json({"sys_sn": sys_sn, "summary": summary, "raw": raw})
        return 0

    print(f"[info] sysSn={sys_sn}")
    for key, value in summary.items():
        print(f"[info] {key}={value}")
    if args.show_raw:
        print("[raw]")
        _print_json(raw)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manual AlphaESS OpenAPI probe for site listing and power snapshots.")
    parser.add_argument("--env-file", default=".env", help="Optional KEY=VALUE file to preload before reading env vars")
    parser.add_argument("--app-id", help="AlphaESS app id (defaults to ALPHAESS_APP_ID)")
    parser.add_argument("--app-secret", help="AlphaESS app secret (defaults to ALPHAESS_APP_SECRET)")
    parser.add_argument(
        "--base-url",
        default=_env("ALPHAESS_BASE_URL", "https://openapi.alphaess.com/api"),
        help="AlphaESS OpenAPI base URL",
    )
    parser.add_argument("--timeout", type=float, default=float(_env("ALPHAESS_POLL_TIMEOUT_SEC", "12.0")), help="HTTP timeout seconds")
    parser.add_argument(
        "--verify-ssl",
        dest="verify_ssl",
        action="store_true",
        default=_env_bool("ALPHAESS_VERIFY_SSL", True),
        help="Verify TLS certificates (default: on)",
    )
    parser.add_argument("--no-verify-ssl", dest="verify_ssl", action="store_false", help="Disable TLS certificate verification")

    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser("list-sites", help="List AlphaESS sites visible to the configured account")
    list_parser.add_argument("--json", action="store_true", help="Emit JSON")
    list_parser.set_defaults(func=_cmd_list_sites)

    power_parser = subparsers.add_parser("last-power", help="Fetch the latest power snapshot for one site")
    power_parser.add_argument("--sys-sn", help="Explicit sysSn value or 1-based numeric selector")
    power_parser.add_argument(
        "--unit-index",
        type=int,
        default=int(_env("ALPHAESS_UNIT_INDEX", "1") or 1),
        help="Fallback 1-based site index when --sys-sn is not provided",
    )
    power_parser.add_argument("--show-raw", action="store_true", help="Print the raw AlphaESS response after the summary")
    power_parser.add_argument("--json", action="store_true", help="Emit JSON")
    power_parser.set_defaults(func=_cmd_last_power)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        _load_env_file(args.env_file)
        return int(args.func(args))
    except KeyboardInterrupt:
        print("[error] interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
