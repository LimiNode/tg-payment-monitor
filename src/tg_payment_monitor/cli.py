from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Sequence
from math import ceil
from time import monotonic

from .config import ConfigError, Settings
from .telegram import TelegramMonitor


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run one read-only Telegram payment monitor")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--env", "--env-file", dest="env_path")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check-config", action="store_true")
    modes.add_argument("--check-sources", action="store_true", help="Read configured providers without SQLite or Telegram")
    parser.add_argument("--allow-missing-secrets", action="store_true")
    args = parser.parse_args(argv)
    try:
        settings = Settings.from_files(args.config, args.env_path)
    except (ConfigError, OSError) as exc:
        raise SystemExit(f"Configuration error: {exc}") from None
    missing = settings.missing_secrets()
    if args.allow_missing_secrets and not args.check_config:
        parser.error("--allow-missing-secrets requires --check-config")
    required = () if args.check_sources else missing if args.check_config else settings.missing_telegram_settings()
    if required and not args.allow_missing_secrets:
        raise SystemExit("Missing required settings: " + ", ".join(required))
    if args.check_config:
        print(f"Configuration structure OK for {settings.instance_name}")
        if missing: print("Still required before startup: " + ", ".join(missing))
        return
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # HTTP client request logs can include query-string API credentials.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    if args.check_sources:
        if not asyncio.run(_check_sources(settings)):
            raise SystemExit(1)
        return
    asyncio.run(TelegramMonitor(settings).run())


async def _check_sources(settings: Settings) -> bool:
    import httpx

    from .monitor import source_for
    from .balance_rpc import BalanceRpc
    from .providers import ProviderError

    ok = True
    limited_until: dict[str, float] = {}
    async with httpx.AsyncClient(timeout=settings.request_timeout_seconds) as client:
        for wallet in settings.wallets:
            if not wallet.enabled:
                print(f"{wallet.id}: disabled")
                continue
            rpc_url = settings.balance_rpc_url(wallet)
            if rpc_url:
                key = "rpc:" + wallet.provider
                if limited_until.get(key, 0) > monotonic():
                    print(f"{wallet.id}: RPC balance provider cooldown active")
                    ok = False
                else:
                    try:
                        await BalanceRpc(client).read(wallet, rpc_url)
                    except ProviderError as exc:
                        print(f"{wallet.id}: RPC balance {exc.status.replace('_', ' ')}")
                        if exc.status == "rate_limited":
                            limited_until[key] = monotonic() + max(settings.poll_interval_seconds, exc.retry_after or 0)
                        ok = False
                    except Exception:
                        print(f"{wallet.id}: RPC balance invalid provider response")
                        ok = False
                    else:
                        print(f"{wallet.id}: RPC balance read succeeded")
            if settings.missing_provider_settings(wallet):
                print(f"{wallet.id}: not configured")
                ok = False
                continue
            remaining = max(0, ceil(limited_until.get(wallet.provider, 0.0) - monotonic()))
            if remaining:
                print(f"{wallet.id}: provider cooldown active ({remaining}s)")
                ok = False
                continue
            try:
                _, items = await source_for(settings, wallet, client).read(wallet)
            except ProviderError as exc:
                print(f"{wallet.id}: {exc.status.replace('_', ' ')}")
                if exc.status == "rate_limited":
                    limited_until[wallet.provider] = monotonic() + max(settings.poll_interval_seconds, exc.retry_after or 0)
                ok = False
            except Exception:
                print(f"{wallet.id}: invalid provider response")
                ok = False
            else:
                print(f"{wallet.id}: read succeeded ({len(items)} operations)")
    return ok


if __name__ == "__main__": main()
