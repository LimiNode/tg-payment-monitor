from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from time import monotonic
from typing import Any
from weakref import WeakKeyDictionary

import httpx

from .config import Settings, Wallet
from .models import IncomingTransaction, WalletSnapshot


class ProviderError(RuntimeError):
    def __init__(self, message: str, *, status: str = "unavailable", retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class BaseProvider:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def _get(self, url: str, **kwargs: Any) -> Any:
        return await self._request("GET", url, **kwargs)

    async def _post(self, url: str, **kwargs: Any) -> Any:
        return await self._request("POST", url, **kwargs)

    async def _request(self, method: str, url: str, **kwargs: Any) -> Any:
        try:
            response = await self.client.request(method, url, follow_redirects=False, **kwargs)
            if response.status_code in {401, 403}:
                raise ProviderError("Authorization required", status="authorization_required")
            if response.status_code == 429:
                retry = response.headers.get("Retry-After", "")
                retry_after = int(retry) if retry.isascii() and retry.isdigit() and len(retry) <= 8 else None
                raise ProviderError("Rate limited", status="rate_limited", retry_after=retry_after)
            response.raise_for_status()
            return response.json(parse_float=Decimal)
        except (httpx.HTTPError, ValueError):
            raise ProviderError("Provider request failed") from None


# ERC-20 and TRC-20 share an event signature and 32-byte ABI words.
_TRANSFER = "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
_MAX_PAGES = 100


def _integer(value: Any, *, base: int = 10) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str):
        try:
            return int(value, base)
        except ValueError:
            pass
    raise ProviderError("Provider returned an invalid integer")


def _timestamp(value: Any, *, milliseconds: bool = False) -> datetime:
    try:
        timestamp = _integer(value)
        seconds, fraction = divmod(timestamp, 1000) if milliseconds else (timestamp, 0)
        return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=fraction * 1000)
    except (ValueError, OverflowError, OSError):
        raise ProviderError("Provider returned an invalid block timestamp") from None


def _decimal(value: Any, decimals: int) -> Decimal:
    if not 0 <= decimals <= 36:
        raise ProviderError("Provider returned invalid token decimals")
    return Decimal(f"{_integer(value)}e-{decimals}")


def _mapping(value: Any) -> dict:
    if not isinstance(value, dict):
        raise ProviderError("Provider returned an invalid object")
    return value


def _rows(value: Any) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ProviderError("Provider returned an invalid transaction list")
    return value


def _cursor(checkpoint: str | None, kind: str, overlap: int) -> int:
    if checkpoint is None or not checkpoint.startswith(f"{kind}:"):
        # Older database checkpoints were timestamps. Make one complete pass to
        # migrate them, since they don't prove which blocks were queried.
        return 0
    return max(0, _integer(checkpoint.split(":", 1)[1]) - overlap)


def _hex(value: Any, length: int) -> str:
    raw = str(value or "").lower().removeprefix("0x")
    return raw if len(raw) == length and all(char in "0123456789abcdef" for char in raw) else ""


def _hash(value: Any) -> str:
    result = _hex(value, 64)
    if not result:
        raise ProviderError("Provider returned an invalid transaction ID")
    return result


def _token_amount(log: dict, recipient: str) -> int | None:
    topics = log.get("topics")
    if not isinstance(topics, list) or len(topics) != 3 or _hex(topics[0], 64) != _TRANSFER:
        return None
    source, destination = (_hex(topic, 64) for topic in topics[1:])
    if destination != recipient.zfill(64) or source == destination:
        return None
    data = _hex(log.get("data"), 64)
    if not source or not data:
        raise ProviderError("Provider returned an invalid transfer log")
    return _integer(data, base=16)


class BitcoinProvider(BaseProvider):
    PAGE_SIZE = 25

    def __init__(self, client: httpx.AsyncClient, base_url: str):
        super().__init__(client)
        self.base_url = base_url.rstrip("/")

    async def read(self, wallet: Wallet, *, checkpoint: str | None = None) -> tuple[WalletSnapshot, list[IncomingTransaction]]:
        now = datetime.now(timezone.utc)
        endpoint = f"{self.base_url}/address/{wallet.address}"
        stats = _mapping(_mapping(await self._get(endpoint)).get("chain_stats"))
        balance = _decimal(_integer(stats.get("funded_txo_sum")) - _integer(stats.get("spent_txo_sum")), 8)
        tip = _integer(await self._get(f"{self.base_url}/blocks/tip/height"))
        # Esplora has no reliable receipt timestamp for an unmined transfer.
        upper = max(0, tip - max(1, wallet.confirmations_required) + 1)
        lower = _cursor(checkpoint, "block", 12)
        if lower > upper:
            raise ProviderError("Bitcoin head fell behind the previous scan")
        incoming: list[IncomingTransaction] = []
        path = f"{endpoint}/txs/chain"
        seen: set[str] = set()
        for _ in range(_MAX_PAGES):
            page = _rows(await self._get(path))
            crossed_checkpoint = False
            for tx in page:
                status = _mapping(tx.get("status"))
                if status.get("confirmed") is not True:
                    raise ProviderError("Bitcoin confirmed history returned an unconfirmed transaction")
                height = _integer(status.get("block_height"))
                if height < lower:
                    crossed_checkpoint = True
                    continue
                if height > upper:
                    continue
                received = sum(_integer(output.get("value")) for output in _rows(tx.get("vout"))
                               if output.get("scriptpubkey_address") == wallet.address)
                spent = 0
                for input_ in _rows(tx.get("vin")):
                    previous = input_.get("prevout")
                    if previous and _mapping(previous).get("scriptpubkey_address") == wallet.address:
                        spent += _integer(previous.get("value"))
                if received <= spent:
                    continue
                tx_id = _hash(tx.get("txid"))
                incoming.append(IncomingTransaction(
                    wallet.id, wallet.provider, wallet.asset, tx_id, _decimal(received - spent, 8),
                    tip - height + 1, _timestamp(status.get("block_time")), now,
                    f"https://mempool.space/tx/{tx_id}",
                ))
            if crossed_checkpoint or len(page) < self.PAGE_SIZE:
                break
            last_id = _hash(page[-1].get("txid"))
            if last_id in seen:
                raise ProviderError("Bitcoin history pagination did not advance")
            seen.add(last_id)
            path = f"{endpoint}/txs/chain/{last_id}"
        else:
            raise ProviderError("Bitcoin history exceeded the page limit")
        return WalletSnapshot(wallet.id, wallet.provider, wallet.asset, balance, now, f"block:{upper}"), incoming


class EthereumProvider(BaseProvider):
    PAGE_SIZE = 100
    MIN_REQUEST_INTERVAL = 0.60  # Conservative floor confirmed by the bounded native scan.
    _last_request: WeakKeyDictionary = WeakKeyDictionary()

    def __init__(self, client: httpx.AsyncClient, base_url: str, api_key: str, *, include_balance: bool = True):
        super().__init__(client)
        self.base_url, self.api_key = base_url, api_key
        self.include_balance = include_balance

    async def _query(self, module: str, action: str, **params: Any) -> Any:
        elapsed = monotonic() - self._last_request.get(self.client, 0.0)
        if elapsed < self.MIN_REQUEST_INTERVAL:
            await asyncio.sleep(self.MIN_REQUEST_INTERVAL - elapsed)
        self._last_request[self.client] = monotonic()
        body = _mapping(await self._get(self.base_url, params={
            "module": module, "action": action, "chainid": "1", "apikey": self.api_key, **params,
        }))
        result = body.get("result")
        if module == "proxy" and body.get("jsonrpc") == "2.0" and "error" not in body and result is not None:
            return result
        if module != "proxy" and str(body.get("status")) == "1":
            return result
        message = str(body.get("message", "")).lower()
        reason = result.lower() if isinstance(result, str) else ""
        if action in {"txlist", "tokentx", "txlistinternal"} and (
            (message == "no transactions found" and result == []) or reason == "no transactions found"
        ):
            return []
        if "rate limit" in reason:
            raise ProviderError("Etherscan rate limit reached", status="rate_limited")
        if "api key" in reason:
            raise ProviderError("Etherscan API key rejected", status="authorization_required")
        raise ProviderError(f"Etherscan rejected {action}")

    async def _history(self, action: str, params: dict):
        seen_first_rows = set()
        for number in range(1, _MAX_PAGES + 1):
            page = _rows(await self._query("account", action, **params, page=number, offset=self.PAGE_SIZE, sort="asc"))
            if not page:
                return
            first = (page[0].get("hash"), page[0].get("traceId"), page[-1].get("hash"), page[-1].get("traceId"))
            # Token history has no log index, so repeated boundaries can be legitimate.
            if action != "tokentx" and first in seen_first_rows:
                raise ProviderError("Ethereum history pagination did not advance")
            seen_first_rows.add(first)
            for tx in page:
                yield tx
            if len(page) < self.PAGE_SIZE:
                return
        raise ProviderError("Ethereum history exceeded the page limit")

    async def read(self, wallet: Wallet, *, checkpoint: str | None = None) -> tuple[WalletSnapshot, list[IncomingTransaction]]:
        now = datetime.now(timezone.utc)
        address = _hex(wallet.address, 40)
        contract = _hex(wallet.token_contract, 40)
        if not address or (wallet.token_contract and not contract):
            raise ProviderError("Invalid Ethereum address or token contract")
        decimals = 18
        params = {"address": f"0x{address}"}
        balance_action = "balance"
        history_action = "txlist"
        if contract:
            params["contractaddress"] = f"0x{contract}"
            balance_action, history_action = "tokenbalance", "tokentx"
            response = await self._query("proxy", "eth_call", to=params["contractaddress"], data="0x313ce567", tag="latest")
            decimals = _integer(response, base=16)
            if wallet.token_decimals is not None and wallet.token_decimals != decimals:
                raise ProviderError("Ethereum token decimals do not match the configuration")
        balance = (_decimal(await self._query("account", balance_action, **params, tag="latest"), decimals)
                   if self.include_balance else None)
        tip = _integer(await self._query("proxy", "eth_blockNumber"), base=16)
        upper = max(0, tip - max(1, wallet.confirmations_required) + 1)
        lower = _cursor(checkpoint, "block", 300)
        if lower > upper:
            raise ProviderError("Ethereum head fell behind the previous scan")
        incoming: list[IncomingTransaction] = []
        fetched: set[str] = set()
        scan = {**params, "startblock": lower, "endblock": upper}
        async for tx in self._history(history_action, scan):
            if _hex(tx.get("to"), 40) != address or _hex(tx.get("from"), 40) == address:
                continue
            height = _integer(tx.get("blockNumber"))
            if not lower <= height <= upper:
                raise ProviderError("Ethereum history returned a transaction outside the requested range")
            if not contract and str(tx.get("isError")) != "0":
                continue
            if contract and _hex(tx.get("contractAddress"), 40) != contract:
                continue
            if contract and _integer(tx.get("tokenDecimal")) != decimals:
                raise ProviderError("Etherscan token metadata does not match the contract decimals")
            tx_id = "0x" + _hash(tx.get("hash"))
            if tx_id in fetched:
                continue
            occurred = _timestamp(tx.get("timeStamp"))
            if contract:
                receipt = _mapping(await self._query("proxy", "eth_getTransactionReceipt", txhash=tx_id))
                if _integer(receipt.get("blockNumber"), base=16) != height or _hash(receipt.get("transactionHash")) != tx_id[2:]:
                    raise ProviderError("Ethereum receipt does not match the indexed transaction")
                if _integer(receipt.get("status"), base=16) != 1:
                    raise ProviderError("Ethereum token transfer has an unsuccessful receipt")
                amounts = []
                # The receipt order supplies a transaction-local ID, unaffected
                # by the transaction's position in a block.
                for index, log in enumerate(_rows(receipt.get("logs"))):
                    if _hex(log.get("address"), 40) == contract:
                        amount = _token_amount(log, address)
                        if amount is not None:
                            amounts.append((str(index), amount))
                if not amounts:
                    raise ProviderError("Ethereum receipt lacks the indexed incoming transfer")
            else:
                amounts = [("", _integer(tx.get("value")))]
            fetched.add(tx_id)
            for event_id, units in amounts:
                if units > 0:
                    incoming.append(IncomingTransaction(
                        wallet.id, wallet.provider, wallet.asset, tx_id, _decimal(units, decimals),
                        tip - height + 1, occurred, now, f"https://etherscan.io/tx/{tx_id}", event_id=event_id,
                    ))
        if not contract:
            async for tx in self._history("txlistinternal", scan):
                target = tx.get("to") or tx.get("contractAddress")
                if _hex(target, 40) != address or _hex(tx.get("from"), 40) == address or str(tx.get("isError")) != "0":
                    continue
                if tx.get("type") not in {"call", "create", "create2", "suicide", "selfdestruct", "self-destruct"}:
                    continue
                units = _integer(tx.get("value"))
                if units <= 0:
                    continue
                height = _integer(tx.get("blockNumber"))
                if not lower <= height <= upper:
                    raise ProviderError("Ethereum trace is outside the requested range")
                tx_id = "0x" + _hash(tx.get("hash"))
                trace_id = str(tx.get("traceId") or "")
                if not trace_id or not all(char.isdigit() or char == "_" for char in trace_id):
                    raise ProviderError("Ethereum trace has no valid event ID")
                incoming.append(IncomingTransaction(
                    wallet.id, wallet.provider, wallet.asset, tx_id, _decimal(units, decimals),
                    tip - height + 1, _timestamp(tx.get("timeStamp")), now,
                    f"https://etherscan.io/tx/{tx_id}", event_id=f"trace-{trace_id}",
                ))
        return WalletSnapshot(wallet.id, wallet.provider, wallet.asset, balance, now, f"block:{upper}"), incoming


class TronProvider(BaseProvider):
    PAGE_SIZE = 200
    # TronGrid counts endpoint-weighted Credits, so spacing is deliberately conservative.
    MIN_REQUEST_INTERVAL = 1.10
    _last_request: WeakKeyDictionary = WeakKeyDictionary()

    def __init__(self, client: httpx.AsyncClient, base_url: str, api_key: str, *, include_balance: bool = True):
        super().__init__(client)
        self.base_url = base_url.rstrip("/")
        self.headers = {"TRON-PRO-API-KEY": api_key} if api_key else {}
        self.include_balance = include_balance

    async def _request(self, method: str, url: str, **kwargs: Any) -> Any:
        elapsed = monotonic() - self._last_request.get(self.client, 0.0)
        if elapsed < self.MIN_REQUEST_INTERVAL:
            await asyncio.sleep(self.MIN_REQUEST_INTERVAL - elapsed)
        self._last_request[self.client] = monotonic()
        return await super()._request(method, url, **kwargs)

    async def _constant(self, address: str, contract: str, function: str, parameter: str = "") -> int:
        body = _mapping(await self._post(f"{self.base_url}/walletsolidity/triggerconstantcontract", headers=self.headers, json={
            "owner_address": address, "contract_address": contract, "function_selector": function, "parameter": parameter,
        }))
        ret = _rows(_mapping(body.get("transaction")).get("ret"))
        words = body.get("constant_result")
        word = _hex(words[0], 64) if isinstance(words, list) and words else ""
        if _mapping(body.get("result")).get("result") is not True or not ret or ret[0].get("ret") not in (None, "SUCESS", "SUCCESS") or not word:
            raise ProviderError("TRON constant call failed")
        return _integer(word, base=16)

    @staticmethod
    def _block(body: Any) -> dict:
        return _mapping(_mapping(_mapping(body).get("block_header")).get("raw_data"))

    async def _history(self, endpoint: str, params: dict):
        params = dict(params)
        seen_cursors: set[str] = set()
        for _ in range(_MAX_PAGES):
            body = _mapping(await self._get(endpoint, params=params, headers=self.headers))
            if body.get("success") is not True:
                raise ProviderError("TronGrid rejected the history request")
            for tx in _rows(body.get("data")):
                yield tx
            meta = _mapping(body.get("meta", {}))
            fingerprint = meta.get("fingerprint")
            if not fingerprint:
                if _mapping(meta.get("links", {})).get("next"):
                    raise ProviderError("TRON pagination cursor is missing")
                return
            if not isinstance(fingerprint, str) or fingerprint in seen_cursors:
                raise ProviderError("TRON history pagination did not advance")
            seen_cursors.add(fingerprint)
            params["fingerprint"] = fingerprint
        raise ProviderError("TRON history exceeded the page limit")

    async def _solid_receipt(self, tx_id: str) -> dict:
        receipt = _mapping(await self._post(
            f"{self.base_url}/walletsolidity/gettransactioninfobyid",
            json={"value": tx_id}, headers=self.headers,
        ))
        if _hash(receipt.get("id")) != tx_id:
            raise ProviderError("TRON receipt does not match the indexed transaction")
        return receipt

    async def read(self, wallet: Wallet, *, checkpoint: str | None = None) -> tuple[WalletSnapshot, list[IncomingTransaction]]:
        now = datetime.now(timezone.utc)
        address = _tron_address(wallet.address)
        contract = _tron_address(wallet.token_contract)
        if not address or (wallet.token_contract and not contract):
            raise ProviderError("Invalid TRON address or token contract")
        endpoint = f"{self.base_url}/v1/accounts/{wallet.address}"
        if contract:
            decimals = await self._constant(address, contract, "decimals()")
            if wallet.token_decimals is not None and wallet.token_decimals != decimals:
                raise ProviderError("TRON token decimals do not match the configuration")
            balance = (_decimal(await self._constant(address, contract, "balanceOf(address)", address[2:].zfill(64)), decimals)
                       if self.include_balance else None)
        else:
            decimals = 6
            balance = None
            if self.include_balance:
                account_data = _mapping(await self._get(
                    endpoint, params={"only_confirmed": "true"}, headers=self.headers,
                ))
                if account_data.get("success") is not True:
                    raise ProviderError("TronGrid rejected the balance request")
                accounts = _rows(account_data.get("data"))
                balance = _decimal(accounts[0].get("balance", 0) if accounts else 0, decimals)

        head = self._block(await self._get(f"{self.base_url}/wallet/getnowblock", headers=self.headers))
        solid = self._block(await self._get(f"{self.base_url}/walletsolidity/getnowblock", headers=self.headers))
        tip = _integer(head.get("number"))
        solid_height = _integer(solid.get("number"))
        upper = min(solid_height, max(0, tip - max(1, wallet.confirmations_required) + 1))
        if upper != solid_height:
            solid = self._block(await self._post(
                f"{self.base_url}/walletsolidity/getblockbynum", headers=self.headers, json={"num": upper},
            ))
            if _integer(solid.get("number", 0)) != upper:
                raise ProviderError("TRON returned the wrong solidified block")
        upper_time = _integer(solid.get("timestamp"))
        lower_time = _cursor(checkpoint, "time-ms", 7_200_000)
        if lower_time > upper_time:
            raise ProviderError("TRON solidified head fell behind the previous scan")

        params = {
            "only_confirmed": "true", "only_to": "true", "limit": self.PAGE_SIZE,
            "order_by": "block_timestamp,asc",
            "min_block_timestamp": lower_time, "max_block_timestamp": upper_time,
        }
        history_url = endpoint + "/transactions"
        if contract:
            history_url += "/trc20"
            params["contract_address"] = wallet.token_contract
        incoming: list[IncomingTransaction] = []
        fetched: set[str] = set()
        def credit(tx_id: str, height: int, timestamp: int, units: int, event_id: str = "") -> None:
            if height > upper or not lower_time <= timestamp <= upper_time:
                raise ProviderError("TRON history returned a transaction outside the requested range")
            if units > 0:
                incoming.append(IncomingTransaction(
                    wallet.id, wallet.provider, wallet.asset, tx_id, _decimal(units, decimals),
                    tip - height + 1, _timestamp(timestamp, milliseconds=True), now,
                    f"https://tronscan.org/#/transaction/{tx_id}", event_id=event_id,
                ))

        async for tx in self._history(history_url, params):
            if contract:
                token = _mapping(tx.get("token_info"))
                if tx.get("type") != "Transfer" or _tron_address(token.get("address")) != contract:
                    continue
                if _tron_address(tx.get("to")) != address or _tron_address(tx.get("from")) == address:
                    continue
                if _integer(token.get("decimals")) != decimals:
                    raise ProviderError("TronGrid token metadata does not match the contract decimals")
                tx_id = _hash(tx.get("transaction_id"))
                if tx_id in fetched:
                    continue
                receipt = await self._solid_receipt(tx_id)
                if receipt.get("result") == "FAILED" or _mapping(receipt.get("receipt")).get("result") != "SUCCESS":
                    raise ProviderError("TRON token transfer has no successful solidified receipt")
                height, timestamp = _integer(receipt.get("blockNumber")), _integer(receipt.get("blockTimeStamp"))
                matched = False
                for index, log in enumerate(_rows(receipt.get("log"))):
                    if "41" + _hex(log.get("address"), 40) == contract:
                        amount = _token_amount(log, address[2:])
                        if amount is not None:
                            matched = True
                            credit(tx_id, height, timestamp, amount, str(index))
                if not matched:
                    raise ProviderError("TRON receipt lacks the indexed incoming transfer")
                fetched.add(tx_id)
                continue

            contracts = _rows(_mapping(tx.get("raw_data")).get("contract"))
            status = _rows(tx.get("ret"))
            for index, transfer in enumerate(contracts):
                if transfer.get("type") not in {"TransferContract", "TriggerSmartContract"}:
                    continue
                value = _mapping(_mapping(transfer.get("parameter")).get("value"))
                target_key = "to_address" if transfer["type"] == "TransferContract" else "contract_address"
                if _tron_address(value.get(target_key)) != address or _tron_address(value.get("owner_address")) == address:
                    continue
                if index >= len(status) or status[index].get("contractRet") != "SUCCESS":
                    continue
                amount_key = "amount" if transfer["type"] == "TransferContract" else "call_value"
                credit(_hash(tx.get("txID")), _integer(tx.get("blockNumber")), _integer(tx.get("block_timestamp")),
                       _integer(value.get(amount_key, 0)), f"contract-{index}" if index else "")

        if not contract:
            receipts: dict[str, dict] = {}
            async for tx in self._history(endpoint + "/internal-transactions", params):
                if _tron_address(tx.get("to_address")) != address or _tron_address(tx.get("from_address")) == address:
                    continue
                detail = _mapping(tx.get("data"))
                if detail.get("rejected") is True or detail.get("note") not in {"call", "create", "suicide"}:
                    continue
                units = _integer(_mapping(detail.get("call_value", {})).get("_", 0))
                if units <= 0:
                    continue
                tx_id = _hash(tx.get("tx_id"))
                if tx_id not in receipts:
                    receipts[tx_id] = await self._solid_receipt(tx_id)
                receipt = receipts[tx_id]
                if receipt.get("result") == "FAILED" or _mapping(receipt.get("receipt")).get("result") != "SUCCESS":
                    continue
                credit(tx_id, _integer(receipt.get("blockNumber")), _integer(receipt.get("blockTimeStamp")),
                       units, "internal-" + _hash(tx.get("internal_tx_id")))
        return WalletSnapshot(wallet.id, wallet.provider, wallet.asset, balance, now, f"time-ms:{upper_time}"), incoming


def _tron_address(value: Any) -> str:
    """Normalize native TRON hex and verified base58check addresses."""
    raw = str(value or "").strip()
    if not raw.startswith("T"):
        address = _hex(raw, 42)
        return address if address.startswith("41") else ""
    if len(raw) != 34:
        return ""
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    number = 0
    for char in raw:
        index = alphabet.find(char)
        if index < 0:
            return ""
        number = number * 58 + index
    decoded = number.to_bytes((number.bit_length() + 7) // 8, "big")
    payload, checksum = decoded[:-4], decoded[-4:]
    if len(payload) != 21 or payload[0] != 0x41 or sha256(sha256(payload).digest()).digest()[:4] != checksum:
        return ""
    return payload.hex()

def provider_for(settings: Settings, wallet: Wallet, client: httpx.AsyncClient) -> BaseProvider:
    if wallet.provider == "bitcoin": return BitcoinProvider(client, settings.bitcoin_api_url)
    if wallet.provider == "ethereum": return EthereumProvider(client, settings.ethereum_api_url, settings.ethereum_api_key, include_balance=not settings.ethereum_balance_rpc_url)
    if wallet.provider == "tron": return TronProvider(client, settings.tron_api_url, settings.tron_api_key, include_balance=not settings.tron_balance_rpc_url)
    raise ProviderError(f"Unsupported provider: {wallet.provider}")
