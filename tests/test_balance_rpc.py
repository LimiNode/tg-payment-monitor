import asyncio
import json
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest

from test_monitor import settings
from tg_payment_monitor.balance_rpc import BalanceRpc
from tg_payment_monitor.config import ConfigError, Settings, Wallet
from tg_payment_monitor.models import WalletSnapshot
from tg_payment_monitor.monitor import PaymentMonitor
from tg_payment_monitor.providers import ProviderError, provider_for

ETH = "0x" + "1" * 40
TOKEN = "0x" + "2" * 40
TRON = "41" + "1" * 40
TRON_TOKEN = "41" + "2" * 40


@pytest.fixture(autouse=True)
def no_rpc_sleep(monkeypatch):
    monkeypatch.setattr(BalanceRpc, "MIN_REQUEST_INTERVAL", 0)


@pytest.mark.parametrize("wallet", [
    Wallet("eth", "ethereum", ETH, "ETH"),
    Wallet("usdt", "ethereum", ETH, "USDT", TOKEN, token_decimals=6),
    Wallet("usdc", "ethereum", ETH, "USDC", TOKEN, token_decimals=6),
    Wallet("trx", "tron", TRON, "TRX"),
    Wallet("trc20", "tron", TRON, "USDT", TRON_TOKEN, token_decimals=6),
])
def test_five_rpc_balances_validate_network_contract_units_and_no_credentials(wallet):
    calls = []
    units = 123456789012345678901234567890
    def handle(request):
        assert "TRON-PRO-API-KEY" not in request.headers
        assert "authorization" not in request.headers
        assert not request.url.query
        data = json.loads(request.content)
        calls.append(data)
        if wallet.provider == "ethereum":
            if data["method"] == "eth_chainId":
                result = "0x1"
            elif data["method"] == "eth_getBalance":
                assert data["params"] == [ETH, "latest"]
                result = hex(units)
            else:
                assert data["method"] == "eth_call"
                assert data["params"][0]["to"] == TOKEN
                selector = data["params"][0]["data"]
                if selector == "0x313ce567":
                    result = f"{6:#066x}"
                else:
                    assert selector == "0x70a08231" + ETH[2:].zfill(64)
                    result = f"{units:#066x}"
            body = {"jsonrpc": "2.0", "id": 1, "result": result}
        elif wallet.token_contract:
            assert request.url.path == "/walletsolidity/triggerconstantcontract"
            assert data["owner_address"] == TRON and data["contract_address"] == TRON_TOKEN
            if data["function_selector"] == "decimals()":
                value = 6
            else:
                assert data["function_selector"] == "balanceOf(address)"
                assert data["parameter"] == TRON[2:].zfill(64)
                value = units
            body = {"result": {"result": True}, "transaction": {"ret": [{"ret": "SUCCESS"}]},
                    "constant_result": [f"{value:064x}"]}
        else:
            assert request.url.path == "/walletsolidity/getaccount"
            assert data == {"address": TRON}
            body = {"address": TRON, "balance": units}
        return httpx.Response(200, json=body)
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await BalanceRpc(client).read(wallet, "https://rpc.fixture")
    snapshot = asyncio.run(run())
    decimals = 18 if wallet.asset == "ETH" else 6
    assert snapshot.balance == Decimal(f"{units}e-{decimals}")
    assert snapshot.cursor is None
    assert snapshot.wallet_id == wallet.id


@pytest.mark.parametrize("body", [
    {"jsonrpc": "2.0", "id": 1, "result": "0x2"},
    {"jsonrpc": "2.0", "id": True, "result": "0x1"},
    {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "private-secret"}},
])
def test_rpc_rejects_wrong_chain_id_response_id_or_error_without_leaking_body(body):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))) as client:
            await BalanceRpc(client).read(Wallet("eth", "ethereum", ETH, "ETH"), "https://rpc.fixture")
    with pytest.raises(ProviderError) as caught:
        asyncio.run(run())
    assert "private-secret" not in str(caught.value)


@pytest.mark.parametrize("result", ["0x", "0x00", "-1", 1, None])
def test_native_ethereum_malformed_balance_never_becomes_zero(result):
    def handle(request):
        method = json.loads(request.content)["method"]
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1,
                                         "result": "0x1" if method == "eth_chainId" else result})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            await BalanceRpc(client).read(Wallet("eth", "ethereum", ETH, "ETH"), "https://rpc.fixture")
    with pytest.raises(ProviderError):
        asyncio.run(run())


def test_token_decimal_mismatch_stops_before_reading_balance():
    calls = []
    def handle(request):
        data = json.loads(request.content)
        calls.append(data["method"])
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1,
                                         "result": "0x1" if data["method"] == "eth_chainId" else f"{18:#066x}"})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            await BalanceRpc(client).read(Wallet("usdt", "ethereum", ETH, "USDT", TOKEN, token_decimals=6), "https://rpc.fixture")
    with pytest.raises(ProviderError, match="decimals mismatch"):
        asyncio.run(run())
    assert calls == ["eth_chainId", "eth_call"]


@pytest.mark.parametrize("body", [{"address": "41" + "3" * 40, "balance": 5},
                                 {"address": TRON, "balance": True}, {"address": TRON, "balance": -1}])
def test_tron_rejects_wrong_account_and_invalid_units(body):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))) as client:
            await BalanceRpc(client).read(Wallet("trx", "tron", TRON, "TRX"), "https://rpc.fixture")
    with pytest.raises(ProviderError):
        asyncio.run(run())


@pytest.mark.parametrize(("body", "code", "expected"), [
    ({"jsonrpc": "2.0", "id": 1, "error": {"code": -32005, "message": "private-secret"}}, 200, "rate_limited"),
    ({"Error": "The key exceeds the frequency limit private-secret"}, 200, "rate_limited"),
    ({"error": "private-secret"}, 429, "rate_limited"),
])
def test_rpc_throttle_errors_are_safe_and_preserve_http_retry_after(body, code, expected):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda r: httpx.Response(code, json=body, headers={"Retry-After": "300"}))) as client:
            await BalanceRpc(client).read(Wallet("eth", "ethereum", ETH, "ETH"), "https://rpc.fixture")
    with pytest.raises(ProviderError) as caught:
        asyncio.run(run())
    assert caught.value.status == expected
    if code == 429:
        assert caught.value.retry_after == 300
    assert "private-secret" not in str(caught.value)


@pytest.mark.parametrize("value", ["https://user:secret@rpc.fixture", "https://rpc.fixture/?key=secret",
                                   "file:///private", "https://rpc.fixture:bad", "https://rpc fixture"])
def test_balance_rpc_configuration_rejects_bad_urls_without_echoing_secrets(tmp_path, value):
    with pytest.raises(ConfigError) as caught:
        Settings._build({"providers": {"ethereum": {"balance_rpc_url": value}},
                         "wallets": [{"id": "eth", "provider": "ethereum", "address": ETH}]}, {}, tmp_path)
    assert value not in str(caught.value)


def test_fresh_balance_survives_history_failure_and_cooldown_without_advancing_checkpoint(tmp_path, monkeypatch):
    import tg_payment_monitor.monitor as module
    config = replace(settings(tmp_path), ethereum_balance_rpc_url="https://rpc.fixture", ethereum_api_key="fixture",
                     wallets=(Wallet("eth", "ethereum", ETH, "ETH"),))
    monitor = PaymentMonitor(config)
    old = WalletSnapshot("eth", "ethereum", "ETH", Decimal("1"), datetime.now(timezone.utc), "block:100")
    monitor.store.record_poll(old, [], confirmations=1, baseline=True)
    reads = []
    async def balance(self, wallet, url):
        reads.append(wallet.id)
        return replace(old, balance=Decimal("2"), observed_at=datetime.now(timezone.utc), cursor=None)
    class FailedHistory:
        async def read(self, *args, **kwargs):
            raise ProviderError("Rate limited", status="rate_limited")
    monkeypatch.setattr(BalanceRpc, "read", balance)
    monkeypatch.setattr(module, "source_for", lambda *args: FailedHistory())
    async def run():
        await monitor.poll_once()
        await monitor.poll_once()
    asyncio.run(run())
    assert reads == ["eth", "eth"]
    assert monitor.store.balances()[0].balance == Decimal("2")
    assert monitor.store.checkpoint("eth") == "block:100"
    assert monitor.store.recent_transactions() == []
    assert monitor.store.pending_notifications() == 0
    assert monitor.balance_health["eth"]["status"] == "active"
    assert monitor.provider_health["eth"]["status"] == "rate_limited"


def test_history_success_cannot_overwrite_failed_rpc_balance_or_create_false_income(tmp_path, monkeypatch):
    import tg_payment_monitor.monitor as module
    config = replace(settings(tmp_path), ethereum_balance_rpc_url="https://rpc.fixture", ethereum_api_key="fixture",
                     wallets=(Wallet("eth", "ethereum", ETH, "ETH"),))
    monitor = PaymentMonitor(config)
    old = WalletSnapshot("eth", "ethereum", "ETH", Decimal("1"), datetime.now(timezone.utc))
    monitor.store.update_balance(old)
    async def fail(*args):
        raise ProviderError("RPC failed")
    class History:
        async def read(self, wallet, **kwargs):
            return replace(old, balance=Decimal("999"), cursor="block:200"), []
    monkeypatch.setattr(BalanceRpc, "read", fail)
    monkeypatch.setattr(module, "source_for", lambda *args: History())
    asyncio.run(monitor.poll_once())
    assert monitor.store.balances() == [old]
    assert monitor.store.checkpoint("eth") == "block:200"
    assert monitor.balance_health["eth"]["status"] == "unavailable"
    assert monitor.provider_health["eth"]["status"] == "active"
    assert monitor.store.recent_transactions() == []


def test_indexer_factory_disables_balance_calls_only_when_rpc_is_configured(tmp_path):
    config = settings(tmp_path)
    async def run():
        async with httpx.AsyncClient() as client:
            for network in ("ethereum", "tron"):
                wallet = Wallet("wallet", network, ETH if network == "ethereum" else TRON)
                assert provider_for(config, wallet, client).include_balance is True
                changed = replace(config, **{network + "_balance_rpc_url": "https://rpc.fixture"})
                assert provider_for(changed, wallet, client).include_balance is False
    asyncio.run(run())


def test_telegram_reports_history_and_rpc_failure_separately(tmp_path):
    from unittest.mock import AsyncMock
    from test_telegram import monitor as telegram_monitor, callback, PrivateMessage
    bot = telegram_monitor(tmp_path)
    config = replace(bot.settings, ethereum_balance_rpc_url="https://rpc.fixture", ethereum_api_key="fixture",
                     wallets=(Wallet("eth", "ethereum", ETH, "ETH"),))
    bot.settings = config
    bot.monitor = PaymentMonitor(config)
    bot.monitor._poll = AsyncMock(return_value=[])
    old = WalletSnapshot("eth", "ethereum", "ETH", Decimal("3"), datetime.now(timezone.utc))
    bot.monitor.store.update_balance(old)
    bot.monitor.provider_health["eth"] = {"status": "active", "last_success": old.observed_at.isoformat()}
    bot.monitor.balance_health["eth"] = {"status": "unavailable", "last_success": old.observed_at.isoformat()}
    async def run():
        try:
            await bot.monitor.poll_once()
            message = PrivateMessage("/health")
            await callback(bot, "health")(message)
            assert "Service: DEGRADED" in message.answers[0][0]
            assert "RPC balances: 0/1 available" in message.answers[0][0]
            message = PrivateMessage("/balance")
            await callback(bot, "balance")(message)
            assert "3 ETH" in message.answers[0][0] and "RPC unavailable" in message.answers[0][0]
            message = PrivateMessage("/status")
            await callback(bot, "status")(message)
            assert "RPC balance: unavailable" in message.answers[0][0]
            assert "OK (live)" in message.answers[0][0]
            message = PrivateMessage("/refresh")
            await callback(bot, "refresh")(message)
            assert "RPC balances: 0/1 available" in message.answers[-1][0]
        finally:
            await bot.bot.session.close()
    asyncio.run(run())


def test_rpc_cooldown_does_not_block_history_or_promote_a_balance_to_checkpoint(tmp_path, monkeypatch):
    import tg_payment_monitor.monitor as module
    config = replace(settings(tmp_path), ethereum_balance_rpc_url="https://rpc.fixture", ethereum_api_key="fixture",
                     wallets=(Wallet("eth", "ethereum", ETH, "ETH"),))
    monitor = PaymentMonitor(config)
    calls = []
    async def fail(*args):
        calls.append("rpc")
        raise ProviderError("Rate limited", status="rate_limited", retry_after=300)
    class History:
        async def read(self, wallet, **kwargs):
            calls.append("history")
            return WalletSnapshot(wallet.id, wallet.provider, wallet.asset, None, datetime.now(timezone.utc), "block:200"), []
    monkeypatch.setattr(BalanceRpc, "read", fail)
    monkeypatch.setattr(module, "source_for", lambda *args: History())
    async def run():
        await monitor.poll_once()
        await monitor.poll_once()
    asyncio.run(run())
    assert calls == ["rpc", "history", "history"]
    assert monitor.store.checkpoint("eth") == "block:200"
    assert monitor.store.balances() == []
