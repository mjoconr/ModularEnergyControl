#!/usr/bin/env python3
from __future__ import annotations

import argparse
import time
from datetime import datetime, timezone

from logging_setup import setup_logging
from modular_control import load_config, load_runtime_controller


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the modular energy control runtime")
    parser.add_argument("--config", default="config.yaml", help="Path to YAML config file")
    parser.add_argument("--once", action="store_true", help="Run one control cycle and exit")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    config = load_config(args.config)
    controller = load_runtime_controller(args.config)
    log = setup_logging("modular_control")

    loop_interval_sec = float(config.site.get("loop_interval_sec", 2))
    log.info(
        "[start] modular_control config=%s site=%s loop_interval=%.1fs",
        config.path,
        config.site.get("name", ""),
        loop_interval_sec,
    )

    try:
        while True:
            now = datetime.now(timezone.utc)
            event = controller.run_cycle(now)
            log.info(
                "target=%sW export_allowed=%s allocations=%s",
                event.decision.target_site_generation_w,
                event.decision.export_allowed,
                len(event.allocation.inverter_allocations),
            )
            if args.once:
                break
            time.sleep(loop_interval_sec)
    except KeyboardInterrupt:
        log.info("[stop] interrupted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
