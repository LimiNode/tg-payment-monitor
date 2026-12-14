"""Independent, read-only balances. Never produces transactions or checkpoints."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from time import monotonic
from weakref import WeakKeyDictionary

from .config import Wallet
from .models import WalletSnapshot
from .providers import BaseProvider, ProviderError, _decimal, _hex, _mapping, _rows, _tron_address


def _check_error(body):
    error = body.get("error", body.get("Error"))
    if error is not None:
        code = error.get("code") if isinstance(error, dict) else None
        message = error.get("message", "") if isinstance(error, dict) else error
        limited = code == -32005 or (isinstance(message, str) and any(
            term in message.lower() for term in ("rate limit", "frequency limit", "too many requests", "quota exceeded")))
        raise ProviderError("Balance RPC rate limited" if limited else "Balance RPC rejected the request",
                            status="rate_limited" if limited else "unavailable")


class BalanceRpc(BaseProvider):
    MIN_REQUEST_INTERVAL = 1.1
    _last_request: WeakKeyDictionary = WeakKeyDictionary()

    async def _request(self, method, url, **kwargs):
        elapsed = monotonic() - self._last_request.get(self.client, 0.0)
        if elapsed < self.MIN_REQUEST_INTERVAL:
            await asyncio.sleep(self.MIN_REQUEST_INTERVAL - elapsed)
        self._last_request[self.client] = monotonic()
        return await super()._request(method, url, **kwargs)

    async def _ethereum(self, url, method, params):
        body = _mapping(await self._post(url, json={
            "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
        }))
        _check_error(body)
        if body.get("jsonrpc") != "2.0" or type(body.get("id")) is not int or body["id"] != 1 or "error" in body:
            raise ProviderError("Ethereum balance RPC rejected the request")
        result = body.get("result")
        if not isinstance(result, str):
            raise ProviderError("Invalid Ethereum balance RPC result")
        return result

    async def _constant(self, url, address, contract, function, parameter=""):
        body = _mapping(await self._post(url + "/walletsolidity/triggerconstantcontract", json={
            "owner_address": address, "contract_address": contract,
            "function_selector": function, "parameter": parameter,
        }))
        _check_error(body)
        ret = _rows(_mapping(body.get("transaction")).get("ret"))
        words = body.get("constant_result")
        word = _hex(words[0], 64) if isinstance(words, list) and words else ""
        if (_mapping(body.get("result")).get("result") is not True or not ret
                or ret[0].get("ret") not in (None, "SUCESS", "SUCCESS") or not word):
            raise ProviderError("TRON balance RPC constant call failed")
        return int(word, 16)

    async def read(self, wallet: Wallet, url: str) -> WalletSnapshot:
        if wallet.provider == "ethereum":
            address, contract = _hex(wallet.address, 40), _hex(wallet.token_contract, 40)
            if not address or (wallet.token_contract and not contract):
                raise ProviderError("Invalid Ethereum balance address or contract")
            if await self._ethereum(url, "eth_chainId", []) != "0x1":
                raise ProviderError("Ethereum balance RPC is not mainnet")
            if contract:
                if wallet.token_decimals is None:
                    raise ProviderError("Configure token_decimals for RPC balances")
                target = {"to": "0x" + contract, "data": "0x313ce567"}
                word = _hex(await self._ethereum(url, "eth_call", [target, "latest"]), 64)
                if not word or int(word, 16) != wallet.token_decimals:
                    raise ProviderError("Ethereum RPC token decimals mismatch")
                decimals = wallet.token_decimals
                target["data"] = "0x70a08231" + address.zfill(64)
                word = _hex(await self._ethereum(url, "eth_call", [target, "latest"]), 64)
                if not word:
                    raise ProviderError("Invalid Ethereum token balance word")
                units = int(word, 16)
            else:
                decimals = 18
                value = await self._ethereum(url, "eth_getBalance", ["0x" + address, "latest"])
                if not re.fullmatch(r"0x(?:0|[1-9a-fA-F][0-9a-fA-F]{0,63})", value):
                    raise ProviderError("Invalid Ethereum balance quantity")
                units = int(value, 16)
        elif wallet.provider == "tron":
            address, contract = _tron_address(wallet.address), _tron_address(wallet.token_contract)
            if not address or (wallet.token_contract and not contract):
                raise ProviderError("Invalid TRON balance address or contract")
            if contract:
                decimals = await self._constant(url, address, contract, "decimals()")
                if wallet.token_decimals is None or decimals != wallet.token_decimals:
                    raise ProviderError("TRON RPC token decimals mismatch")
                units = await self._constant(url, address, contract, "balanceOf(address)", address[2:].zfill(64))
            else:
                decimals = 6
                body = _mapping(await self._post(url + "/walletsolidity/getaccount", json={"address": address}))
                _check_error(body)
                if "error" in body or "Error" in body or (body and _tron_address(body.get("address")) != address):
                    raise ProviderError("TRON balance RPC returned another account or an error")
                units = body.get("balance", 0)
                if type(units) is not int or units < 0:
                    raise ProviderError("Invalid TRON balance quantity")
        else:
            raise ProviderError("Unsupported RPC balance network")
        return WalletSnapshot(wallet.id, wallet.provider, wallet.asset, _decimal(units, decimals),
                              datetime.now(timezone.utc))
