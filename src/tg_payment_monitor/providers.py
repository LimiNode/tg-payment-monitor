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


class BitcoinProvider(BaseProvider):
    def __init__(self, client: httpx.AsyncClient, base_url: str):
        super().__init__(client)
        self.base_url = base_url.rstrip("/")

    async def read(self, wallet: Wallet) -> tuple[WalletSnapshot, list[IncomingTransaction]]:
        address = await self._get(f"{self.base_url}/address/{wallet.address}")
        txs = await self._get(f"{self.base_url}/address/{wallet.address}/txs")
        stats = address.get("chain_stats", {})
        balance = Decimal(int(stats.get("funded_txo_sum", 0)) - int(stats.get("spent_txo_sum", 0))) / Decimal(100_000_000)
        now = datetime.now(timezone.utc)
        incoming: list[IncomingTransaction] = []
        for tx in txs if isinstance(txs, list) else []:
            received = sum(int(vout.get("value", 0)) for vout in tx.get("vout", []) if wallet.address in (vout.get("scriptpubkey_address"),))
            spent = sum(int(vin.get("prevout", {}).get("value", 0)) for vin in tx.get("vin", []) if wallet.address == vin.get("prevout", {}).get("scriptpubkey_address"))
            amount = received - spent
            if amount <= 0:
                continue
            status = tx.get("status", {})
            confirmations = 1 if status.get("confirmed") else 0
            incoming.append(IncomingTransaction(wallet.id, "bitcoin", wallet.asset, tx.get("txid", ""), Decimal(amount) / Decimal(100_000_000), confirmations, now, f"https://mempool.space/tx/{tx.get('txid', '')}"))
        return WalletSnapshot(wallet.id, "bitcoin", wallet.asset, balance, now), incoming


class EthereumProvider(BaseProvider):
    def __init__(self, client: httpx.AsyncClient, base_url: str, api_key: str):
        super().__init__(client)
        self.base_url, self.api_key = base_url, api_key

    async def read(self, wallet: Wallet) -> tuple[WalletSnapshot, list[IncomingTransaction]]:
        common = {"chainid": "1", "address": wallet.address, "apikey": self.api_key}
        balance_data = await self._get(self.base_url, params={**common, "module": "account", "action": "balance", "tag": "latest"})
        if str(balance_data.get("status")) not in {"1", "0"}:
            raise ProviderError("Etherscan balance response is invalid")
        balance = Decimal(str(balance_data.get("result", "0"))) / Decimal(10**18)
        tx_data = await self._get(self.base_url, params={**common, "module": "account", "action": "txlist", "startblock": 0, "endblock": 99999999, "page": 1, "offset": 100, "sort": "desc"})
        now = datetime.now(timezone.utc)
        incoming = []
        for tx in tx_data.get("result", []) if isinstance(tx_data.get("result"), list) else []:
            if str(tx.get("to", "")).lower() != wallet.address.lower() or str(tx.get("isError", "0")) != "0":
                continue
            incoming.append(IncomingTransaction(wallet.id, "ethereum", wallet.asset, str(tx.get("hash")), Decimal(str(tx.get("value", "0"))) / Decimal(10**18), int(tx.get("confirmations", 0)), now, f"https://etherscan.io/tx/{tx.get('hash', '')}"))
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
            tx_data = await self._get(f"{self.base_url}/v1/accounts/{wallet.address}/transactions", params={"only_to": "true", "limit": 200}, headers=headers)
            for tx in tx_data.get("data", []):
                contract = (tx.get("raw_data", {}).get("contract") or [{}])[0]
                value = contract.get("parameter", {}).get("value", {})
                if contract.get("type") != "TransferContract" or value.get("to_address") is None:
                    continue
                incoming.append(IncomingTransaction(wallet.id, "tron", "TRX", tx.get("txID", ""), Decimal(int(value.get("amount", 0))) / Decimal(1_000_000), 1 if tx.get("ret", [{}])[0].get("contractRet") == "SUCCESS" else 0, now, f"https://tronscan.org/#/transaction/{tx.get('txID', '')}"))
        else:
            tx_data = await self._get(f"{self.base_url}/v1/accounts/{wallet.address}/transactions/trc20", params={"only_to": "true", "limit": 200, "contract_address": wallet.token_contract}, headers=headers)
            for tx in tx_data.get("data", []):
                if str(tx.get("to", "")).lower() != wallet.address.lower() or str(tx.get("token_info", {}).get("address", "")).lower() != wallet.token_contract.lower():
                    continue
                decimals = int(tx.get("token_info", {}).get("decimals", 6))
                incoming.append(IncomingTransaction(wallet.id, "tron", wallet.asset, tx.get("transaction_id", ""), Decimal(str(tx.get("value", "0"))) / Decimal(10**decimals), 1, now, f"https://tronscan.org/#/transaction/{tx.get('transaction_id', '')}"))
        return WalletSnapshot(wallet.id, "tron", wallet.asset, balance, now), incoming


def provider_for(settings: Settings, wallet: Wallet, client: httpx.AsyncClient) -> BaseProvider:
    if wallet.provider == "bitcoin": return BitcoinProvider(client, settings.bitcoin_api_url)
    if wallet.provider == "ethereum": return EthereumProvider(client, settings.ethereum_api_url, settings.ethereum_api_key)
    if wallet.provider == "tron": return TronProvider(client, settings.tron_api_url, settings.tron_api_key)
    raise ProviderError(f"Unsupported provider: {wallet.provider}")
