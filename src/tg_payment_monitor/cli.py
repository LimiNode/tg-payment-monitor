from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Sequence

from .config import ConfigError, Settings
from .telegram import TelegramMonitor


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run one read-only Telegram payment monitor")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--env", "--env-file", dest="env_path")
    parser.add_argument("--check-config", action="store_true")
    parser.add_argument("--allow-missing-secrets", action="store_true")
    args = parser.parse_args(argv)
    try:
        settings = Settings.from_files(args.config, args.env_path)
    except (ConfigError, OSError) as exc:
        raise SystemExit(f"Configuration error: {exc}") from None
    missing = settings.missing_secrets()
    if args.allow_missing_secrets and not args.check_config:
        parser.error("--allow-missing-secrets requires --check-config")
    if missing and not args.allow_missing_secrets:
        raise SystemExit("Missing required settings: " + ", ".join(missing))
    if args.check_config:
        print(f"Configuration structure OK for {settings.instance_name}")
        if missing: print("Still required before startup: " + ", ".join(missing))
        return
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(TelegramMonitor(settings).run())


if __name__ == "__main__": main()
