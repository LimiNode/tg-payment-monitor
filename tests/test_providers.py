from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from tg_payment_monitor.config import Wallet
from tg_payment_monitor.providers import BitcoinProvider, TronProvider, _tron_address


class Response:
    def __init__(self, body): self.body = body
    def raise_for_status(self): return None
    def json(self): return self.body


class Client:
    def __init__(self, responses): self.responses = iter(responses)
    async def get(self, *args, **kwargs): return Response(next(self.responses))


def test_bitcoin_provider_reports_net_incoming_amount():
    client = Client([
        {"chain_stats": {"funded_txo_sum": 200000000, "spent_txo_sum": 50000000}},
        [{"txid": "abc", "status": {"confirmed": True}, "vout": [{"value": 125000000, "scriptpubkey_address": "addr"}], "vin": []}],
    ])
    snapshot, txs = asyncio.run(BitcoinProvider(client, "https://mempool").read(Wallet("btc", "bitcoin", "addr", "BTC")))
    assert snapshot.balance == 1.5
    assert txs[0].amount == 1.25
    assert txs[0].confirmations == 1


def test_bitcoin_provider_uses_tip_and_block_height_for_confirmations():
    client = Client([
        {"chain_stats": {"funded_txo_sum": 100000000, "spent_txo_sum": 0}},
        [{"txid": "deep", "status": {"confirmed": True, "block_height": 98, "block_time": 1700000000}, "vout": [{"value": 100000000, "scriptpubkey_address": "addr"}], "vin": []}],
        100,
    ])
    _, txs = asyncio.run(BitcoinProvider(client, "https://mempool").read(Wallet("btc", "bitcoin", "addr", "BTC")))
    assert txs[0].confirmations == 3
    assert txs[0].occurred_at.year == 2023


def test_bitcoin_provider_follows_chain_pages():
    first = [{"txid": f"tx-{i}", "status": {"confirmed": True}, "vout": [{"value": 100, "scriptpubkey_address": "addr"}], "vin": []} for i in range(25)]
    second = [{"txid": "last", "status": {"confirmed": True}, "vout": [{"value": 200, "scriptpubkey_address": "addr"}], "vin": []}]
    client = Client([{"chain_stats": {"funded_txo_sum": 0, "spent_txo_sum": 0}}, first, second])
    _, txs = asyncio.run(BitcoinProvider(client, "https://mempool").read(Wallet("btc", "bitcoin", "addr", "BTC")))
    assert len(txs) == 26


def test_tron_token_provider_filters_contract_address():
    client = Client([
        {"data": [{"balance": 0}]},
        {"data": [{"balance": "2500000", "token_info": {"address": "contract", "decimals": 6}}]},
        {"data": [{"transaction_id": "tx", "to": "address", "token_info": {"address": "contract", "decimals": 6}, "value": "1000000"}, {"transaction_id": "fake", "to": "address", "token_info": {"address": "other", "decimals": 6}, "value": "1000000"}]},
    ])
    wallet = Wallet("usdt", "tron", "address", "USDT", token_contract="contract")
    snapshot, txs = asyncio.run(TronProvider(client, "https://tron", "key").read(wallet))
    assert snapshot.balance == 2.5
    assert [tx.tx_id for tx in txs] == ["tx"]


def test_tron_native_provider_rejects_wrong_recipient():
    client = Client([
        {"data": [{"balance": 1000000}]},
        {"data": [
            {"txID": "wrong", "raw_data": {"contract": [{"type": "TransferContract", "parameter": {"value": {"to_address": "other", "amount": 1000000}}}]}, "ret": [{"contractRet": "SUCCESS"}]},
            {"txID": "right", "raw_data": {"contract": [{"type": "TransferContract", "parameter": {"value": {"to_address": "address", "amount": 2000000}}}]}, "ret": [{"contractRet": "SUCCESS"}]},
        ]},
    ])
    _, txs = asyncio.run(TronProvider(client, "https://tron", "key").read(Wallet("trx", "tron", "address", "TRX")))
    assert [tx.tx_id for tx in txs] == ["right"]


def test_tron_base58_and_hex_addresses_normalize_to_same_value():
    assert _tron_address("T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb") == "410000000000000000000000000000000000000000"
