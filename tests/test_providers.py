from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from tg_payment_monitor.config import Wallet
from tg_payment_monitor.providers import BitcoinProvider, TronProvider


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
