from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

from dotenv import dotenv_values
import yaml


class ConfigError(ValueError):
    pass


DONATION_PROVIDERS = {"donatepay", "donationalerts"}


@dataclass(frozen=True, slots=True)
class Wallet:
    id: str
    provider: str
    address: str
    asset: str = "native"
    token_contract: str | None = None
    confirmations_required: int = 1
    enabled: bool = True
    token_decimals: int | None = None


@dataclass(frozen=True, slots=True)
class Settings:
    instance_name: str
    bot_name: str
    telegram_bot_token: str = field(repr=False)
    telegram_admin_chat_id: int
    telegram_admin_user_ids: tuple[int, ...]
    database_path: str
    poll_interval_seconds: int
    request_timeout_seconds: float
    wallets: tuple[Wallet, ...]
    bitcoin_api_url: str
    ethereum_api_url: str
    ethereum_api_key: str = field(repr=False)
    tron_api_url: str
    tron_api_key: str = field(repr=False)
    log_level: str = "INFO"
    initial_sync_mode: str = "resume"
    donatepay_token: str = field(default="", repr=False)
    donatepay_timezone: str = ""
    donationalerts_client_id: str = ""
    donationalerts_client_secret: str = field(default="", repr=False)
    donationalerts_token_file: Path | None = None
    donationalerts_timezone: str = ""
    ethereum_balance_rpc_url: str = ""
    tron_balance_rpc_url: str = ""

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
        if chat_id < 0 or (chat_id > 0 and chat_id not in admin_ids):
            raise ConfigError("TELEGRAM_ADMIN_CHAT_ID must be the owner's private chat ID included in TELEGRAM_ADMIN_USER_IDS")
        wallets: list[Wallet] = []
        wallet_ids: set[str] = set()
        for raw in data.get("wallets", []):
            if not isinstance(raw, dict) or not {"id", "provider"} <= raw.keys():
                raise ConfigError("Each source needs id and provider")
            try:
                confirmations = int(raw.get("confirmations_required", 1))
            except (TypeError, ValueError) as exc:
                raise ConfigError("confirmations_required must be an integer") from exc
            wallet_id = str(raw["id"]).strip()
            provider = str(raw["provider"]).lower().strip()
            if provider not in {"bitcoin", "ethereum", "tron"} | DONATION_PROVIDERS:
                raise ConfigError("Unsupported source provider")
            address = str(raw.get("address") or "").strip()
            if confirmations < 0 or not wallet_id or ":" in wallet_id or wallet_id in wallet_ids:
                raise ConfigError("Source id or confirmation count is invalid")
            if provider not in DONATION_PROVIDERS and not address:
                raise ConfigError("Each chain source needs an address")
            if provider in DONATION_PROVIDERS and any(item.provider == provider for item in wallets):
                raise ConfigError("Only one account per donation provider is supported per instance")
            asset = str(raw.get("asset", "native")).strip()
            contract = raw.get("token_contract")
            decimals = raw.get("token_decimals")
            if decimals is not None and (type(decimals) is not int or not 0 <= decimals <= 36):
                raise ConfigError("token_decimals must be an integer from 0 to 36")
            if provider in {"ethereum", "tron"} and asset.upper() not in {"NATIVE", "ETH" if provider == "ethereum" else "TRX"} and not contract:
                raise ConfigError("Token sources need an exact token_contract")
            wallet_ids.add(wallet_id)
            wallets.append(Wallet(wallet_id, provider, address, asset,
                                  contract, confirmations, bool(raw.get("enabled", True)), decimals))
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
        donatepay = providers.get("donatepay", {}) or {}
        alerts = providers.get("donationalerts", {}) or {}
        balance_urls = {}
        for network in ("ethereum", "tron"):
            value = (providers.get(network, {}) or {}).get("balance_rpc_url", "")
            if not isinstance(value, str):
                raise ConfigError("balance_rpc_url must be a URL string")
            value = value.strip()
            if value:
                try:
                    parsed = urlsplit(value)
                    parsed.port  # Validate the optional numeric port before making requests.
                    valid = parsed.scheme in {"http", "https"} and parsed.hostname and not (
                        parsed.username or parsed.password or parsed.query or parsed.fragment or any(c.isspace() for c in value))
                except ValueError:
                    valid = False
                if not valid:
                    raise ConfigError("balance_rpc_url must be HTTP(S), without userinfo, query or fragment")
            balance_urls[network] = value.rstrip("/")
        token_file = alerts.get("token_file")
        if token_file:
            token_file = (base / Path(token_file).expanduser()).resolve()
        return cls(
            instance_name=str(instance.get("name", "payment-monitor")), bot_name=str(bot.get("name", "LimiNode Treasury")), telegram_bot_token=token,
            telegram_admin_chat_id=chat_id, telegram_admin_user_ids=admin_ids, database_path=str(database), poll_interval_seconds=interval,
            request_timeout_seconds=timeout, wallets=tuple(wallets), bitcoin_api_url=str(providers.get("bitcoin", {}).get("api_url", "https://mempool.space/api")),
            ethereum_api_url=str(providers.get("ethereum", {}).get("api_url", "https://api.etherscan.io/v2/api")), ethereum_api_key=env.get("ETHEREUM_API_KEY", "").strip(),
            tron_api_url=str(providers.get("tron", {}).get("api_url", "https://api.trongrid.io")), tron_api_key=env.get("TRON_API_KEY", "").strip(), log_level=str(data.get("logging", {}).get("level", "INFO")).upper(), initial_sync_mode=initial_sync_mode,
            donatepay_token=env.get("DONATEPAY_TOKEN", "").strip(), donatepay_timezone=str(donatepay.get("timezone", "")),
            donationalerts_client_id=env.get("DONATIONALERTS_CLIENT_ID", "").strip(),
            donationalerts_client_secret=env.get("DONATIONALERTS_CLIENT_SECRET", "").strip(),
            donationalerts_token_file=token_file, donationalerts_timezone=str(alerts.get("timezone", "")),
            ethereum_balance_rpc_url=balance_urls["ethereum"],
            tron_balance_rpc_url=balance_urls["tron"],
        )

    def balance_rpc_url(self, wallet: Wallet) -> str:
        if wallet.provider == "ethereum": return self.ethereum_balance_rpc_url
        if wallet.provider == "tron": return self.tron_balance_rpc_url
        return ""

    def missing_secrets(self) -> tuple[str, ...]:
        missing = list(self.missing_telegram_settings())
        for wallet in self.wallets:
            if wallet.enabled:
                missing.extend(self.missing_provider_settings(wallet))
        return tuple(dict.fromkeys(missing))

    def missing_telegram_settings(self) -> tuple[str, ...]:
        missing = []
        if not self.telegram_bot_token: missing.append("TELEGRAM_BOT_TOKEN")
        if not self.telegram_admin_chat_id: missing.append("TELEGRAM_ADMIN_CHAT_ID")
        if not self.telegram_admin_user_ids: missing.append("TELEGRAM_ADMIN_USER_IDS")
        return tuple(missing)

    def missing_provider_settings(self, wallet: Wallet) -> tuple[str, ...]:
        required = {
            "ethereum": {"ETHEREUM_API_KEY": self.ethereum_api_key},
            "tron": {"TRON_API_KEY": self.tron_api_key},
            "donatepay": {"DONATEPAY_TOKEN": self.donatepay_token},
            "donationalerts": {
                "DONATIONALERTS_CLIENT_ID": self.donationalerts_client_id,
                "DONATIONALERTS_CLIENT_SECRET": self.donationalerts_client_secret,
                "providers.donationalerts.token_file": (
                    self.donationalerts_token_file and self.donationalerts_token_file.is_file()
                ),
            },
        }
        return tuple(name for name, value in required.get(wallet.provider, {}).items() if not value)
