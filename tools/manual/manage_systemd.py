#!/usr/bin/env python3
from __future__ import annotations

import argparse
import getpass
import grp
import pwd
import subprocess
import sys
from pathlib import Path


SERVICE_FILES = {
    "modular-energy-control.service",
    "modular-energy-ingest.service",
    "modular-energy-api.service",
    "modular-energy-ui.service",
    "modular-energy-stack.target",
}


def _unit_texts(install_dir: Path, service_user: str, service_group: str, env_file: Path) -> dict[str, str]:
    py = install_dir / ".venv" / "bin" / "python"
    control = install_dir / "modular_control_runner.py"
    ingest = install_dir / "ingest_to_sqlite.py"
    api = install_dir / "api_server.py"
    ui = install_dir / "ui_server.py"
    config = install_dir / "config.yaml"

    common = "\n".join(
        [
            "[Service]",
            "Type=simple",
            f"User={service_user}",
            f"Group={service_group}",
            f"WorkingDirectory={install_dir}",
            f"EnvironmentFile={env_file}",
        ]
    )

    return {
        "modular-energy-control.service": "\n".join(
            [
                "[Unit]",
                "Description=Modular energy control loop",
                "After=network-online.target",
                "Wants=network-online.target",
                "",
                common,
                f"ExecStart={py} {control} --config {config}",
                "Restart=always",
                "RestartSec=5",
                "",
                "[Install]",
                "WantedBy=modular-energy-stack.target",
                "",
            ]
        ),
        "modular-energy-ingest.service": "\n".join(
            [
                "[Unit]",
                "Description=Modular Energy Control event ingester (JSON -> SQLite)",
                "After=modular-energy-control.service",
                "Wants=modular-energy-control.service",
                "",
                common,
                f"ExecStart={py} {ingest}",
                "Restart=always",
                "RestartSec=5",
                "",
                "[Install]",
                "WantedBy=modular-energy-stack.target",
                "",
            ]
        ),
        "modular-energy-api.service": "\n".join(
            [
                "[Unit]",
                "Description=Modular Energy Control API (CRUD + SSE)",
                "After=modular-energy-ingest.service",
                "Wants=modular-energy-ingest.service",
                "",
                common,
                f"ExecStart={py} {api}",
                "Restart=always",
                "RestartSec=5",
                "",
                "[Install]",
                "WantedBy=modular-energy-stack.target",
                "",
            ]
        ),
        "modular-energy-ui.service": "\n".join(
            [
                "[Unit]",
                "Description=Modular Energy Control UI",
                "After=modular-energy-api.service",
                "Wants=modular-energy-api.service",
                "",
                common,
                f"ExecStart={py} {ui}",
                "Restart=always",
                "RestartSec=5",
                "",
                "[Install]",
                "WantedBy=modular-energy-stack.target",
                "",
            ]
        ),
        "modular-energy-stack.target": "\n".join(
            [
                "[Unit]",
                "Description=Modular Energy Control stack (control + ingest + api + ui)",
                "Wants=modular-energy-control.service modular-energy-ingest.service modular-energy-api.service modular-energy-ui.service",
                "",
                "[Install]",
                "WantedBy=multi-user.target",
                "",
            ]
        ),
    }


def _run(cmd: list[str], *, check: bool = True, dry_run: bool = False) -> int:
    rendered = " ".join(cmd)
    print(f"[cmd] {rendered}")
    if dry_run:
        return 0
    proc = subprocess.run(cmd, check=False)
    if check and proc.returncode != 0:
        raise RuntimeError(f"command failed with exit code {proc.returncode}: {rendered}")
    return int(proc.returncode)


def _resolve_group(service_user: str, explicit_group: str | None) -> str:
    if explicit_group:
        return explicit_group
    return grp.getgrgid(pwd.getpwnam(service_user).pw_gid).gr_name


def _default_install_dir() -> Path:
    return Path(__file__).resolve().parents[2]


def _write_units(output_dir: Path, texts: dict[str, str]) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    for name, text in texts.items():
        (output_dir / name).write_text(text, encoding="utf-8")


def _check_required_paths(install_dir: Path, env_file: Path) -> None:
    required = [
        install_dir / ".venv" / "bin" / "python",
        install_dir / "modular_control_runner.py",
        install_dir / "ingest_to_sqlite.py",
        install_dir / "api_server.py",
        install_dir / "ui_server.py",
        install_dir / "config.yaml",
        env_file,
    ]
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        raise FileNotFoundError("Missing required files:\n" + "\n".join(missing))


def cmd_render(args: argparse.Namespace) -> int:
    install_dir = Path(args.install_dir).expanduser().resolve()
    env_file = Path(args.env_file).expanduser().resolve()
    group = _resolve_group(args.service_user, args.service_group)
    texts = _unit_texts(install_dir, args.service_user, group, env_file)
    output_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else None

    if output_dir is not None:
        _write_units(output_dir, texts)
        print(f"[ok] wrote unit files to {output_dir}")
        return 0

    for name in sorted(texts):
        print(f"### {name}")
        print(texts[name], end="" if texts[name].endswith("\n") else "\n")
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    install_dir = Path(args.install_dir).expanduser().resolve()
    env_file = Path(args.env_file).expanduser().resolve()
    systemd_dir = Path(args.systemd_dir).expanduser().resolve()
    group = _resolve_group(args.service_user, args.service_group)
    _check_required_paths(install_dir, env_file)
    texts = _unit_texts(install_dir, args.service_user, group, env_file)
    if args.dry_run:
        print(f"[dry-run] would install unit files into {systemd_dir}")
        for name in sorted(texts):
            print(f"[dry-run] would write {systemd_dir / name}")
    else:
        _write_units(systemd_dir, texts)
        print(f"[ok] installed unit files into {systemd_dir}")

    if args.reload:
        _run(["systemctl", "daemon-reload"], dry_run=args.dry_run)
    if args.enable:
        _run(["systemctl", "enable", "modular-energy-stack.target"], dry_run=args.dry_run)
    if args.start:
        _run(["systemctl", "start", "modular-energy-stack.target"], dry_run=args.dry_run)
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    systemd_dir = Path(args.systemd_dir).expanduser().resolve()
    names = sorted(SERVICE_FILES)

    if args.stop:
        _run(["systemctl", "stop", "modular-energy-stack.target"], check=False, dry_run=args.dry_run)
    if args.disable:
        _run(["systemctl", "disable", "modular-energy-stack.target"], check=False, dry_run=args.dry_run)

    for name in names:
        path = systemd_dir / name
        if path.exists():
            print(f"[remove] {path}")
            if not args.dry_run:
                path.unlink()

    if args.reload:
        _run(["systemctl", "daemon-reload"], dry_run=args.dry_run)
    if args.reset_failed:
        _run(["systemctl", "reset-failed"], check=False, dry_run=args.dry_run)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Install, render, or remove ModularEnergyControl systemd units for the current repo path and service user."
    )
    default_install = _default_install_dir()
    default_user = getpass.getuser()
    default_group = _resolve_group(default_user, None)
    default_env = default_install / ".env"

    parser.add_argument("--install-dir", default=str(default_install), help="Repo install directory")
    parser.add_argument("--env-file", default=str(default_env), help="Environment file used by the services")
    parser.add_argument("--service-user", default=default_user, help="User the services should run as")
    parser.add_argument("--service-group", default=default_group, help="Group the services should run as")
    parser.add_argument("--systemd-dir", default="/etc/systemd/system", help="Target directory for systemd unit files")
    parser.add_argument("--dry-run", action="store_true", help="Print actions without changing files or calling systemctl")

    subparsers = parser.add_subparsers(dest="command", required=True)

    render = subparsers.add_parser("render", help="Render unit files to stdout or an output directory")
    render.add_argument("--dry-run", action="store_true", help=argparse.SUPPRESS)
    render.add_argument("--output-dir", help="Optional directory to write rendered unit files")
    render.set_defaults(func=cmd_render)

    install = subparsers.add_parser("install", help="Write unit files and optionally reload/enable/start them")
    install.add_argument("--dry-run", action="store_true", help=argparse.SUPPRESS)
    install.add_argument("--no-reload", dest="reload", action="store_false", help="Skip systemctl daemon-reload")
    install.add_argument("--no-enable", dest="enable", action="store_false", help="Skip systemctl enable")
    install.add_argument("--start", action="store_true", help="Start the stack target after install")
    install.set_defaults(func=cmd_install, reload=True, enable=True)

    remove = subparsers.add_parser("remove", help="Stop/disable the stack and remove installed unit files")
    remove.add_argument("--dry-run", action="store_true", help=argparse.SUPPRESS)
    remove.add_argument("--no-stop", dest="stop", action="store_false", help="Skip systemctl stop")
    remove.add_argument("--no-disable", dest="disable", action="store_false", help="Skip systemctl disable")
    remove.add_argument("--no-reload", dest="reload", action="store_false", help="Skip systemctl daemon-reload")
    remove.add_argument("--no-reset-failed", dest="reset_failed", action="store_false", help="Skip systemctl reset-failed")
    remove.set_defaults(func=cmd_remove, stop=True, disable=True, reload=True, reset_failed=True)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("[error] interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
