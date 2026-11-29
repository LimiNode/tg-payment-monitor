from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from dotenv import dotenv_values
import yaml


class ConfigError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Wallet:
    id: str
    provider: str
    address: str
    asset: str = "native"
    token_contract: str | None = None
    confirmations_required: int = 1
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class Settings:
    instance_name: str
    bot_name: str
    telegram_bot_token: str
    telegram_admin_chat_id: int
    telegram_admin_user_ids: tuple[int, ...]
    database_path: str
    poll_interval_seconds: int
    request_timeout_seconds: float
    wallets: tuple[Wallet, ...]
    bitcoin_api_url: str
    ethereum_api_url: str
    ethereum_api_key: str
    tron_api_url: str
    tron_api_key: str
    log_level: str = "INFO"
    initial_sync_mode: str = "resume"

    @classmethod
    def from_files(cls, config_path: str | Path, env_path: str | Path | None = None, *, environ: Mapping[str, str] | None = None) -> "Settings":
        path = Path(config_path).expanduser().resolve()
        if not path.is_file():
            raise ConfigError(f"Config file does not exist: {path}")
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise ConfigError("Invalid YAML configuration") from exc
        if not isinstance(data, dict):
            raise ConfigError("Configuration must be a mapping")
        env_file = Path(env_path).expanduser().resolve() if env_path else path.parent / ".env"
        values: dict[str, str] = {}
        if env_file.is_file():
            values.update({k: str(v or "") for k, v in dotenv_values(env_file, interpolate=False).items() if k})
        values.update({k: v for k, v in (os.environ if environ is None else environ).items()})
        return cls._build(data, values, path.parent)

    @classmethod
    def _build(cls, data: dict, env: Mapping[str, str], base: Path) -> "Settings":
        allowed = {"instance", "bot", "telegram", "polling", "storage", "providers", "wallets", "logging", "sync"}
        unknown = set(data) - allowed
        if unknown:
            raise ConfigError(f"Unknown config sections: {', '.join(sorted(unknown))}")
        instance = data.get("instance", {}) or {}
        bot = data.get("bot", {}) or {}
        telegram = data.get("telegram", {}) or {}
        polling = data.get("polling", {}) or {}
        storage = data.get("storage", {}) or {}
        providers = data.get("providers", {}) or {}
        sync = data.get("sync", {}) or {}
        if not isinstance(data.get("wallets", []), list):
            raise ConfigError("wallets must be a list")
        token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
        try:
            raw_chat_id = env.get("TELEGRAM_ADMIN_CHAT_ID", "").strip() or str(telegram.get("admin_chat_id", "0"))
            chat_id = int(raw_chat_id)
            raw_admin_ids = env.get("TELEGRAM_ADMIN_USER_IDS", "")
            admin_ids = tuple(int(v.strip()) for v in raw_admin_ids.split(",") if v.strip())
        except (TypeError, ValueError) as exc:
            raise ConfigError("Telegram IDs must be integers") from exc
        if not admin_ids:
            configured_ids = telegram.get("admin_user_ids", [])
            try:
                admin_ids = tuple(int(v) for v in configured_ids)
            except (TypeError, ValueError) as exc:
                raise ConfigError("telegram.admin_user_ids must contain integers") from exc
        wallets: list[Wallet] = []
        wallet_ids: set[str] = set()
        for raw in data.get("wallets", []):
            if not isinstance(raw, dict) or not all(key in raw for key in ("id", "provider", "address")):
                raise ConfigError("Each wallet needs id, provider and address")
            try:
                confirmations = int(raw.get("confirmations_required", 1))
            except (TypeError, ValueError) as exc:
                raise ConfigError("confirmations_required must be an integer") from exc
            wallet_id = str(raw["id"]).strip()
            provider = str(raw["provider"]).lower().strip()
            if provider not in {"bitcoin", "ethereum", "tron"}:
                raise ConfigError(f"Unsupported wallet provider: {provider}")
            if confirmations < 0 or not wallet_id or wallet_id in wallet_ids or not str(raw["address"]).strip():
                raise ConfigError("Wallet id/address and confirmation count are invalid")
            wallet_ids.add(wallet_id)
            wallets.append(Wallet(id=wallet_id, provider=provider, address=str(raw["address"]), asset=str(raw.get("asset", "native")), token_contract=raw.get("token_contract"), confirmations_required=confirmations, enabled=bool(raw.get("enabled", True))))
        if not wallets:
            raise ConfigError("At least one wallet is required")
        database = Path(str(storage.get("database", "data/monitor.sqlite3"))).expanduser()
        if not database.is_absolute():
            database = (base / database).resolve()
        interval = int(polling.get("interval_seconds", 60))
        if interval < 10:
            raise ConfigError("polling.interval_seconds must be at least 10")
        timeout = float(polling.get("request_timeout_seconds", 15))
        if timeout <= 0 or timeout > 120:
            raise ConfigError("polling.request_timeout_seconds is out of range")
        initial_sync_mode = str(sync.get("initial_mode", "resume")).lower()
        if initial_sync_mode not in {"baseline", "backfill", "resume"}:
            raise ConfigError("sync.initial_mode must be baseline, backfill or resume")
        return cls(
            instance_name=str(instance.get("name", "payment-monitor")), bot_name=str(bot.get("name", "LimiNode Treasury")), telegram_bot_token=token,
            telegram_admin_chat_id=chat_id, telegram_admin_user_ids=admin_ids, database_path=str(database), poll_interval_seconds=interval,
            request_timeout_seconds=timeout, wallets=tuple(wallets), bitcoin_api_url=str(providers.get("bitcoin", {}).get("api_url", "https://mempool.space/api")),
            ethereum_api_url=str(providers.get("ethereum", {}).get("api_url", "https://api.etherscan.io/v2/api")), ethereum_api_key=env.get("ETHEREUM_API_KEY", "").strip(),
            tron_api_url=str(providers.get("tron", {}).get("api_url", "https://api.trongrid.io")), tron_api_key=env.get("TRON_API_KEY", "").strip(), log_level=str(data.get("logging", {}).get("level", "INFO")).upper(), initial_sync_mode=initial_sync_mode,
        )

    def missing_secrets(self) -> tuple[str, ...]:
        missing = []
        if not self.telegram_bot_token: missing.append("TELEGRAM_BOT_TOKEN")
        if not self.telegram_admin_chat_id: missing.append("TELEGRAM_ADMIN_CHAT_ID")
        if not self.telegram_admin_user_ids: missing.append("TELEGRAM_ADMIN_USER_IDS")
        if any(w.provider == "ethereum" for w in self.wallets) and not self.ethereum_api_key: missing.append("ETHEREUM_API_KEY")
        if any(w.provider == "tron" for w in self.wallets) and not self.tron_api_key: missing.append("TRON_API_KEY")
        return tuple(missing)
