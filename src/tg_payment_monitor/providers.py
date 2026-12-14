from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import httpx

from .config import Settings, Wallet
from .models import IncomingTransaction, WalletSnapshot


class ProviderError(RuntimeError):
    pass


class BaseProvider:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def _get(self, url: str, **kwargs: Any) -> Any:
        try:
            response = await self.client.get(url, **kwargs)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderError(f"provider request failed: {type(exc).__name__}") from exc


def _timestamp(value: Any, *, milliseconds: bool = False) -> datetime | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if milliseconds:
        number /= 1000
    return datetime.fromtimestamp(number, timezone.utc)


def _decimal(value: Any, decimals: int) -> Decimal:
    if decimals < 0 or decimals > 36:
        raise ProviderError("provider returned invalid token decimals")
    try:
        return Decimal(str(value)) / (Decimal(10) ** decimals)
    except Exception as exc:
        raise ProviderError("provider returned invalid amount") from exc


class BitcoinProvider(BaseProvider):
    def __init__(self, client: httpx.AsyncClient, base_url: str):
        super().__init__(client)
        self.base_url = base_url.rstrip("/")

    async def read(self, wallet: Wallet) -> tuple[WalletSnapshot, list[IncomingTransaction]]:
        address = await self._get(f"{self.base_url}/address/{wallet.address}")
        txs: list[dict[str, Any]] = []
        page = await self._get(f"{self.base_url}/address/{wallet.address}/txs")
        for _ in range(20):
            if not isinstance(page, list):
                break
            txs.extend(item for item in page if isinstance(item, dict))
            if len(page) < 25:
                break
            cursor = page[-1].get("txid")
            if not cursor:
                break
            page = await self._get(f"{self.base_url}/address/{wallet.address}/txs/chain", params={"after_txid": cursor})
        stats = address.get("chain_stats", {})
        balance = Decimal(int(stats.get("funded_txo_sum", 0)) - int(stats.get("spent_txo_sum", 0))) / Decimal(100_000_000)
        now = datetime.now(timezone.utc)
        tip = None
        if any(item.get("status", {}).get("confirmed") and item.get("status", {}).get("block_height") for item in txs):
            try:
                tip = int(await self._get(f"{self.base_url}/blocks/tip/height"))
            except ProviderError:
                tip = None
        incoming: list[IncomingTransaction] = []
        for tx in txs:
            received = sum(int(vout.get("value", 0)) for vout in tx.get("vout", []) if wallet.address in (vout.get("scriptpubkey_address"),))
            spent = sum(int(vin.get("prevout", {}).get("value", 0)) for vin in tx.get("vin", []) if wallet.address == vin.get("prevout", {}).get("scriptpubkey_address"))
            amount = received - spent
            if amount <= 0:
                continue
            status = tx.get("status", {})
            block_height = status.get("block_height")
            confirmations = 0
            if status.get("confirmed"):
                confirmations = max(1, tip - int(block_height) + 1) if tip is not None and block_height is not None else 1
            occurred = _timestamp(status.get("block_time")) or _timestamp(tx.get("status", {}).get("block_time")) or now
            incoming.append(IncomingTransaction(wallet.id, "bitcoin", wallet.asset, str(tx.get("txid", "")), Decimal(amount) / Decimal(100_000_000), confirmations, occurred, now, f"https://mempool.space/tx/{tx.get('txid', '')}"))
        return WalletSnapshot(wallet.id, "bitcoin", wallet.asset, balance, now), incoming


class EthereumProvider(BaseProvider):
    def __init__(self, client: httpx.AsyncClient, base_url: str, api_key: str):
        super().__init__(client)
        self.base_url, self.api_key = base_url, api_key

    async def read(self, wallet: Wallet) -> tuple[WalletSnapshot, list[IncomingTransaction]]:
        common = {"chainid": "1", "address": wallet.address, "apikey": self.api_key}
        balance_data = await self._get(self.base_url, params={**common, "module": "account", "action": "balance", "tag": "latest"})
        if str(balance_data.get("status")) != "1":
            raise ProviderError("Etherscan balance response is unavailable")
        balance = Decimal(str(balance_data.get("result", "0"))) / Decimal(10**18)
        txs: list[dict[str, Any]] = []
        for page in range(1, 21):
            tx_data = await self._get(self.base_url, params={**common, "module": "account", "action": "txlist", "startblock": 0, "endblock": 99999999, "page": page, "offset": 100, "sort": "desc"})
            if str(tx_data.get("status")) != "1":
                if page == 1 and tx_data.get("result") not in ([], "No transactions found"):
                    raise ProviderError("Etherscan transaction response is unavailable")
                break
            page_items = tx_data.get("result", []) if isinstance(tx_data.get("result"), list) else []
            txs.extend(page_items)
            if len(page_items) < 100:
                break
        now = datetime.now(timezone.utc)
        incoming = []
        for tx in txs:
            if str(tx.get("to", "")).lower() != wallet.address.lower() or str(tx.get("isError", "0")) != "0":
                continue
            occurred = _timestamp(tx.get("timeStamp")) or now
            incoming.append(IncomingTransaction(wallet.id, "ethereum", wallet.asset, str(tx.get("hash")), _decimal(tx.get("value", "0"), 18), int(tx.get("confirmations", 0)), occurred, now, f"https://etherscan.io/tx/{tx.get('hash', '')}"))
        return WalletSnapshot(wallet.id, "ethereum", wallet.asset, balance, now), incoming


class TronProvider(BaseProvider):
    def __init__(self, client: httpx.AsyncClient, base_url: str, api_key: str):
        super().__init__(client)
        self.base_url, self.api_key = base_url.rstrip("/"), api_key

    async def read(self, wallet: Wallet) -> tuple[WalletSnapshot, list[IncomingTransaction]]:
        headers = {"TRON-PRO-API-KEY": self.api_key} if self.api_key else {}
        account = await self._get(f"{self.base_url}/v1/accounts/{wallet.address}", headers=headers)
        account_row = (account.get("data") or [{}])[0]
        balance = Decimal(int(account_row.get("balance", 0))) / Decimal(1_000_000)
        if wallet.asset.upper() not in {"TRX", "NATIVE"}:
            if not wallet.token_contract:
                raise ProviderError("TRON token wallet requires token_contract")
            holdings = await self._get(f"{self.base_url}/v1/accounts/{wallet.address}/trc20", params={"contract_address": wallet.token_contract}, headers=headers)
            balance = Decimal(0)
            for holding in holdings.get("data", []):
                token_info = holding.get("token_info", {})
                if str(token_info.get("address", "")).lower() == wallet.token_contract.lower():
                    balance = Decimal(str(holding.get("balance", "0"))) / Decimal(10 ** int(token_info.get("decimals", 6)))
                    break
        now = datetime.now(timezone.utc)
        incoming: list[IncomingTransaction] = []
        if wallet.asset.upper() in {"TRX", "NATIVE"}:
            txs: list[dict[str, Any]] = []
            fingerprint = None
            for _ in range(20):
                params = {"only_to": "true", "limit": 200}
                if fingerprint:
                    params["fingerprint"] = fingerprint
                tx_data = await self._get(f"{self.base_url}/v1/accounts/{wallet.address}/transactions", params=params, headers=headers)
                page = tx_data.get("data", []) if isinstance(tx_data.get("data"), list) else []
                txs.extend(page)
                fingerprint = (tx_data.get("meta") or {}).get("fingerprint")
                if not fingerprint or len(page) < 200:
                    break
            for tx in txs:
                contract = (tx.get("raw_data", {}).get("contract") or [{}])[0]
                value = contract.get("parameter", {}).get("value", {})
                if contract.get("type") != "TransferContract" or value.get("to_address") is None or _tron_address(value.get("to_address")) != _tron_address(wallet.address):
                    continue
                ret = tx.get("ret") or []
                if not ret or ret[0].get("contractRet") not in (None, "SUCCESS"):
                    continue
                occurred = _timestamp(tx.get("block_timestamp"), milliseconds=True) or now
                incoming.append(IncomingTransaction(wallet.id, "tron", "TRX", str(tx.get("txID", "")), _decimal(value.get("amount", 0), 6), 1 if ret and ret[0].get("contractRet") == "SUCCESS" else 0, occurred, now, f"https://tronscan.org/#/transaction/{tx.get('txID', '')}"))
        else:
            txs: list[dict[str, Any]] = []
            fingerprint = None
            for _ in range(20):
                params = {"only_to": "true", "limit": 200, "contract_address": wallet.token_contract}
                if fingerprint:
                    params["fingerprint"] = fingerprint
                tx_data = await self._get(f"{self.base_url}/v1/accounts/{wallet.address}/transactions/trc20", params=params, headers=headers)
                page = tx_data.get("data", []) if isinstance(tx_data.get("data"), list) else []
                txs.extend(page)
                fingerprint = (tx_data.get("meta") or {}).get("fingerprint")
                if not fingerprint or len(page) < 200:
                    break
            for tx in txs:
                if _tron_address(tx.get("to")) != _tron_address(wallet.address) or _tron_address(tx.get("token_info", {}).get("address")) != _tron_address(wallet.token_contract):
                    continue
                decimals = int(tx.get("token_info", {}).get("decimals", 6))
                occurred = _timestamp(tx.get("block_timestamp"), milliseconds=True) or now
                event_id = str(tx.get("event_index", tx.get("log_index", "")))
                incoming.append(IncomingTransaction(wallet.id, "tron", wallet.asset, str(tx.get("transaction_id", "")), _decimal(tx.get("value", "0"), decimals), 1, occurred, now, f"https://tronscan.org/#/transaction/{tx.get('transaction_id', '')}", event_id=event_id))
        return WalletSnapshot(wallet.id, "tron", wallet.asset, balance, now), incoming


def _tron_address(value: Any) -> str:
    """Normalize base58check T... and hex 41... TRON addresses."""
    raw = str(value or "").strip()
    if raw.startswith("T"):
        alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
        number = 0
        for char in raw:
            if char not in alphabet:
                return raw.lower()
            number = number * 58 + alphabet.index(char)
        payload = number.to_bytes((number.bit_length() + 7) // 8, "big")
        payload = b"\x00" * (len(raw) - len(payload) - len(raw.lstrip("1"))) + payload
        return payload[:21].hex() if len(payload) >= 21 else raw.lower()
    return raw.lower().removeprefix("0x")


def provider_for(settings: Settings, wallet: Wallet, client: httpx.AsyncClient) -> BaseProvider:
    if wallet.provider == "bitcoin": return BitcoinProvider(client, settings.bitcoin_api_url)
    if wallet.provider == "ethereum": return EthereumProvider(client, settings.ethereum_api_url, settings.ethereum_api_key)
    if wallet.provider == "tron": return TronProvider(client, settings.tron_api_url, settings.tron_api_key)
    raise ProviderError(f"Unsupported provider: {wallet.provider}")
