from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest

from tg_payment_monitor.config import Wallet
from tg_payment_monitor.providers import BitcoinProvider, EthereumProvider, ProviderError, TronProvider, _tron_address


@pytest.mark.parametrize("provider_class", [EthereumProvider, TronProvider])
def test_provider_pacing_is_shared_across_sources_on_one_client(monkeypatch, provider_class):
    import tg_payment_monitor.providers as module
    clock = [1000.0]
    observed = []
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    async def sleep(seconds):
        clock[0] += seconds
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    def handle(request):
        observed.append(clock[0])
        return httpx.Response(200, json={"status": "1", "result": "0"})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            for _ in range(3):
                provider = provider_class(client, "https://fixture.example", "fixture")
                if provider_class is EthereumProvider:
                    await provider._query("account", "balance")
                else:
                    await provider._get("https://fixture.example")
    asyncio.run(run())
    gaps = [b - a for a, b in zip(observed, observed[1:])]
    assert len(gaps) == 2
    assert all(gap == pytest.approx(provider_class.MIN_REQUEST_INTERVAL) for gap in gaps)


BTC_ADDRESS = "bc1qtest"
ETH_ADDRESS = "0x" + "1" * 40
ETH_SENDER = "0x" + "2" * 40
ETH_USDT = "0xdac17f958d2ee523a2206206994597c13d831ec7"
ETH_USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
TRON_ADDRESS = "41" + "1" * 40
TRON_SENDER = "41" + "2" * 40
TRON_USDT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
TRON_USDT_HEX = "41a614f803b6fd780986a42c78ec9c7f77e6ded13c"
TRANSFER = "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def _btc_tx(index, *, block=98, value=125_000_000, inputs=()):
    return {
        "txid": f"{index:064x}",
        "status": {"confirmed": True, "block_height": block, "block_time": 1_700_000_000},
        "vout": [{"value": value, "scriptpubkey_address": BTC_ADDRESS}],
        "vin": list(inputs),
    }


def _btc_response(request, history):
    if request.url.path.endswith("/address/" + BTC_ADDRESS):
        return httpx.Response(200, json={"chain_stats": {"funded_txo_sum": 200_000_000, "spent_txo_sum": 50_000_000}})
    if request.url.path == "/api/blocks/tip/height":
        return httpx.Response(200, text="100")
    return httpx.Response(200, json=history(request))


def test_bitcoin_follows_confirmed_chain_pages_and_reports_block_age():
    first = [_btc_tx(index, block=98) for index in range(25)]
    extra = _btc_tx(25, block=97, value=250_000_000, inputs=[
        {"prevout": None}, {"prevout": {"value": 100_000_000, "scriptpubkey_address": BTC_ADDRESS}},
    ])
    checked = []

    def history(request):
        assert not request.url.query
        checked.append(request.url.path)
        if request.url.path.endswith("/txs/chain"):
            return first
        assert request.url.path.endswith("/txs/chain/" + first[-1]["txid"])
        return [extra]

    async def simulate():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: _btc_response(r, history))) as client:
            return await BitcoinProvider(client, "https://mempool.example/api").read(
                Wallet("btc", "bitcoin", BTC_ADDRESS, "BTC", confirmations_required=3),
            )

    snapshot, txs = asyncio.run(simulate())
    assert len(checked) == 2
    assert snapshot.balance == Decimal("1.5")
    assert snapshot.cursor == "block:98"
    assert len(txs) == 26
    assert txs[0].confirmations == 3
    assert txs[-1].amount == Decimal("1.5")
    assert txs[-1].confirmations == 4
    assert txs[-1].occurred_at == datetime.fromtimestamp(1_700_000_000, timezone.utc)


def test_bitcoin_incomplete_scan_cannot_advance_cursor(monkeypatch):
    monkeypatch.setattr("tg_payment_monitor.providers._MAX_PAGES", 2)
    first = [_btc_tx(index) for index in range(25)]

    async def simulate():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: _btc_response(r, lambda r: first))) as client:
            await BitcoinProvider(client, "https://mempool.example/api").read(
                Wallet("btc", "bitcoin", BTC_ADDRESS, "BTC"),
            )

    with pytest.raises(ProviderError, match="did not advance"):
        asyncio.run(simulate())


def _event(contract, sender, recipient, value):
    assert len(contract.removeprefix("0x")) == 40
    return {
        "address": contract,
        "topics": ["0x" + TRANSFER, "0x" + sender.zfill(64), "0x" + recipient.zfill(64)],
        "data": f"0x{value:064x}",
    }


@pytest.mark.parametrize("asset,contract", [("USDT", ETH_USDT), ("USDC", ETH_USDC)])
def test_ethereum_token_history_uses_exact_contract_and_receipt_events(monkeypatch, asset, contract):
    monkeypatch.setattr(EthereumProvider, "MIN_REQUEST_INTERVAL", 0)
    monkeypatch.setattr(EthereumProvider, "PAGE_SIZE", 2)
    tx_id = "0x" + "a" * 64
    row = {
        "hash": tx_id, "blockNumber": "1000", "timeStamp": "1700000000",
        "from": ETH_SENDER, "to": ETH_ADDRESS, "contractAddress": contract, "tokenDecimal": "6",
    }
    receipt_calls = 0

    def serve(request):
        nonlocal receipt_calls
        params = request.url.params
        assert params["chainid"] == "1"
        action = params["action"]
        if action == "eth_call":
            assert params["to"] == contract
            assert params["data"] == "0x313ce567"
            return httpx.Response(200, json={"jsonrpc": "2.0", "result": "0x6"})
        if action == "tokenbalance":
            assert params["address"] == ETH_ADDRESS
            assert params["contractaddress"] == contract
            return httpx.Response(200, json={"status": "1", "result": "4500000"})
        if action == "eth_blockNumber":
            return httpx.Response(200, json={"jsonrpc": "2.0", "result": hex(1100)})
        if action == "tokentx":
            assert params["contractaddress"] == contract
            assert params["startblock"] == "600"
            assert params["endblock"] == "1098"
            if params["page"] == "1":
                return httpx.Response(200, json={"status": "1", "result": [
                    row, {**row, "hash": "0x" + "b" * 64, "contractAddress": "0x" + "4" * 40},
                ]})
            assert params["page"] == "2"
            return httpx.Response(200, json={"status": "1", "result": [row]})
        assert action == "eth_getTransactionReceipt"
        assert params["txhash"] == tx_id
        receipt_calls += 1
        sender, recipient = ETH_SENDER[2:], ETH_ADDRESS[2:]
        return httpx.Response(200, json={"jsonrpc": "2.0", "result": {
            "transactionHash": tx_id, "blockNumber": hex(1000), "status": "0x1",
            "logs": [
                _event("0x" + "4" * 40, sender, recipient, 35_000_000),
                _event(contract, sender, recipient, 1_250_000),
                _event(contract, recipient, sender, 25_000_000),
                _event(contract, recipient, recipient, 10_000_000),
                _event(contract, sender, recipient, 1_250_000),
            ],
        }})

    async def simulate():
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            return await EthereumProvider(client, "https://eth.example/v2/api", "fixture-key").read(
                Wallet("eth-token", "ethereum", ETH_ADDRESS, asset, contract, 3, token_decimals=6),
                checkpoint="block:900",
            )

    snapshot, txs = asyncio.run(simulate())
    assert snapshot.balance == Decimal("4.5")
    assert snapshot.cursor == "block:1098"
    assert receipt_calls == 1
    assert [(t.event_id, t.amount, t.confirmations) for t in txs] == [
        ("1", Decimal("1.25"), 101), ("4", Decimal("1.25"), 101),
    ]
    assert len({t.key for t in txs}) == 2


def test_ethereum_validates_200_rate_limit_without_leaking_credentials(monkeypatch):
    monkeypatch.setattr(EthereumProvider, "MIN_REQUEST_INTERVAL", 0)

    def serve(_):
        return httpx.Response(200, json={"status": "0", "message": "NOTOK", "result": "Max rate limit reached fixture-key"})

    async def simulate():
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            await EthereumProvider(client, "https://eth.example/v2/api", "fixture-key").read(
                Wallet("eth", "ethereum", ETH_ADDRESS, "ETH"),
            )

    with pytest.raises(ProviderError) as caught:
        asyncio.run(simulate())
    assert caught.value.status == "rate_limited"
    assert "fixture-key" not in str(caught.value)


def test_ethereum_native_tracks_top_level_and_successful_internal_transfers(monkeypatch):
    monkeypatch.setattr(EthereumProvider, "MIN_REQUEST_INTERVAL", 0)
    tx_id = "0x" + "a" * 64
    native = {
        "hash": tx_id, "blockNumber": "1000", "timeStamp": "1700000000", "value": "1500000000000000000",
        "from": ETH_SENDER, "to": ETH_ADDRESS, "isError": "0",
    }

    def serve(request):
        action = request.url.params["action"]
        if action == "balance":
            return httpx.Response(200, json={"status": "1", "result": "4500000000000000000"})
        if action == "eth_blockNumber":
            return httpx.Response(200, json={"jsonrpc": "2.0", "result": hex(1001)})
        if action == "txlist":
            return httpx.Response(200, json={"status": "1", "result": [native]})
        assert action == "txlistinternal"
        return httpx.Response(200, json={"status": "1", "result": [
            {**native, "type": "call", "traceId": "0_1"},
            {**native, "type": "call", "traceId": "0_2", "isError": "1"},
            {**native, "type": "delegatecall", "traceId": "0_3"},
        ]})

    async def simulate():
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            return await EthereumProvider(client, "https://eth.example/v2/api", "fixture-key").read(
                Wallet("eth", "ethereum", ETH_ADDRESS, "ETH"),
            )

    snapshot, txs = asyncio.run(simulate())
    assert snapshot.balance == Decimal("4.5")
    assert [(t.event_id, t.amount, t.confirmations) for t in txs] == [
        ("", Decimal("1.5"), 2), ("trace-0_1", Decimal("1.5"), 2),
    ]


def _tron_tip(path):
    if path == "/wallet/getnowblock":
        return httpx.Response(200, json={"block_header": {"raw_data": {"number": 120, "timestamp": 1_700_000_030_000}}})
    if path == "/walletsolidity/getnowblock":
        return httpx.Response(200, json={"block_header": {"raw_data": {"number": 110, "timestamp": 1_700_000_000_000}}})
    return None


def test_tron_token_uses_constant_balance_solidified_history_and_receipt_events():
    tx_id = "b" * 64
    transfer = {
        "transaction_id": tx_id, "type": "Transfer", "from": TRON_SENDER, "to": TRON_ADDRESS,
        "token_info": {"address": TRON_USDT, "decimals": 6}, "block_timestamp": 1_699_999_999_000,
    }
    receipt_calls = 0

    def serve(request):
        nonlocal receipt_calls
        path = request.url.path
        assert request.headers["TRON-PRO-API-KEY"] == "fixture-key"
        tip = _tron_tip(path)
        if tip:
            return tip
        if path == "/walletsolidity/triggerconstantcontract":
            assert request.method == "POST"
            body = json.loads(request.content)
            assert body["contract_address"] == TRON_USDT_HEX
            assert body["owner_address"] == TRON_ADDRESS
            if body["function_selector"] == "decimals()":
                result = 6
            else:
                assert body["function_selector"] == "balanceOf(address)"
                assert body["parameter"] == TRON_ADDRESS[2:].zfill(64)
                result = 2_500_000
            return httpx.Response(200, json={
                "result": {"result": True}, "constant_result": [f"{result:064x}"], "transaction": {"ret": [{}]},
            })
        if path.endswith("/transactions/trc20"):
            params = request.url.params
            assert params["only_confirmed"] == "true"
            assert params["contract_address"] == TRON_USDT
            if params.get("fingerprint") == "cursor":
                return httpx.Response(200, json={"success": True, "data": [transfer]})
            assert not params.get("fingerprint")
            return httpx.Response(200, json={"success": True, "data": [transfer], "meta": {"fingerprint": "cursor"}})
        assert path == "/walletsolidity/gettransactioninfobyid" and request.method == "POST"
        assert json.loads(request.content) == {"value": tx_id}
        receipt_calls += 1
        address = TRON_USDT_HEX[2:]
        return httpx.Response(200, json={
            "id": tx_id, "receipt": {"result": "SUCCESS"}, "blockNumber": 109,
            "blockTimeStamp": 1_699_999_999_000, "log": [
                _event(address, TRON_SENDER[2:], TRON_ADDRESS[2:], 1_250_000),
                _event("3" * 40, TRON_SENDER[2:], TRON_ADDRESS[2:], 1_250_000),
                _event(address, TRON_SENDER[2:], TRON_ADDRESS[2:], 1_250_000),
            ],
        })

    async def simulate():
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            return await TronProvider(client, "https://tron.example", "fixture-key").read(
                Wallet("tron-usdt", "tron", TRON_ADDRESS, "USDT", TRON_USDT, 4, token_decimals=6),
            )

    snapshot, txs = asyncio.run(simulate())
    assert snapshot.balance == Decimal("2.5")
    assert snapshot.cursor == "time-ms:1700000000000"
    assert receipt_calls == 1
    assert [(t.event_id, t.amount, t.confirmations) for t in txs] == [
        ("0", Decimal("1.25"), 12), ("2", Decimal("1.25"), 12),
    ]


def test_tron_native_uses_solidified_history_and_rejects_wrong_recipient_and_failure():
    def trx(index, recipient, result):
        return {
            "txID": f"{index:064x}", "blockNumber": 109, "block_timestamp": 1_699_999_997_000,
            "raw_data": {"contract": [{
                "type": "TransferContract",
                "parameter": {"value": {"to_address": recipient, "owner_address": TRON_SENDER, "amount": 2_000_000}},
            }]},
            "ret": [{"contractRet": result}],
        }

    def serve(request):
        path = request.url.path
        tip = _tron_tip(path)
        if tip:
            return tip
        if path.endswith("/transactions"):
            assert request.url.params["only_confirmed"] == "true"
            return httpx.Response(200, json={"success": True, "data": [
                trx(1, TRON_SENDER, "SUCCESS"), trx(2, TRON_ADDRESS, "REVERT"), trx(3, TRON_ADDRESS, "SUCCESS"),
            ]})
        if path.endswith("/internal-transactions"):
            assert request.url.params["only_confirmed"] == "true"
            trace = {"block_timestamp": 1_699_999_997_000, "tx_id": f"{3:064x}",
                     "to_address": TRON_ADDRESS, "from_address": TRON_SENDER}
            return httpx.Response(200, json={"success": True, "data": [
                {**trace, "internal_tx_id": f"{4:064x}", "data": {"rejected": False, "note": "call", "call_value": {"_": 1_500_000}}},
                {**trace, "internal_tx_id": f"{5:064x}", "data": {"rejected": True, "note": "call", "call_value": {"_": 3_000_000}}},
            ]})
        if path == "/walletsolidity/gettransactioninfobyid":
            return httpx.Response(200, json={"id": f"{3:064x}", "blockNumber": 109,
                                             "blockTimeStamp": 1_699_999_997_000, "receipt": {"result": "SUCCESS"}})
        return httpx.Response(200, json={"success": True, "data": [{"balance": 3_000_000}]})

    async def simulate():
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            return await TronProvider(client, "https://tron.example", "").read(Wallet("trx", "tron", TRON_ADDRESS, "TRX"))

    snapshot, txs = asyncio.run(simulate())
    assert snapshot.balance == Decimal("3")
    assert [(item.tx_id, item.event_id, item.confirmations) for item in txs] == [
        (f"{3:064x}", "", 12), (f"{3:064x}", f"internal-{4:064x}", 12),
    ]


def test_tron_checks_base58_checksum_and_matches_native_hex():
    assert _tron_address("T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb") == "41" + "0" * 40
    assert _tron_address(TRON_USDT) == TRON_USDT_HEX
    assert _tron_address(TRON_USDT[:-1] + "1") == ""
