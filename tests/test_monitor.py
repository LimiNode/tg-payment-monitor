from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from tg_payment_monitor.config import Settings, Wallet
from tg_payment_monitor.models import IncomingTransaction, WalletSnapshot
from tg_payment_monitor.monitor import PaymentMonitor
from tg_payment_monitor.storage import MonitorStore


def settings(tmp_path: Path) -> Settings:
    return Settings(instance_name="test", bot_name="Treasury", telegram_bot_token="token", telegram_admin_chat_id=-100, telegram_admin_user_ids=(1,), database_path=str(tmp_path / "monitor.sqlite3"), poll_interval_seconds=60, request_timeout_seconds=10, wallets=(Wallet("wallet", "bitcoin", "address", "BTC"),), bitcoin_api_url="http://bitcoin", ethereum_api_url="http://eth", ethereum_api_key="", tron_api_url="http://tron", tron_api_key="")


class FakeProvider:
    async def read(self, wallet):
        now = datetime.now(timezone.utc)
        return WalletSnapshot(wallet.id, wallet.provider, wallet.asset, Decimal("1.25"), now), [IncomingTransaction(wallet.id, wallet.provider, wallet.asset, "tx-1", Decimal("0.25"), 2, now)]


def test_store_deduplicates_and_persists(tmp_path):
    store = MonitorStore(tmp_path / "db.sqlite3")
    now = datetime.now(timezone.utc)
    tx = IncomingTransaction("wallet", "bitcoin", "BTC", "tx", Decimal("0.1"), 1, now)
    assert store.record_transaction(tx) is True
    assert store.record_transaction(tx) is False
    assert store.recent_transactions()[0].amount == Decimal("0.1")


def test_monitor_notifies_only_first_observation(tmp_path, monkeypatch):
    import tg_payment_monitor.monitor as module
    monkeypatch.setattr(module, "provider_for", lambda settings, wallet, client: FakeProvider())
    seen = []
    monitor = PaymentMonitor(settings(tmp_path), on_transaction=lambda tx: _remember(seen, tx))
    async def run():
        assert len(await monitor.poll_once()) == 1
        assert len(await monitor.poll_once()) == 0
    asyncio.run(run())
    assert len(seen) == 1


def test_failed_notification_remains_pending_for_next_poll(tmp_path, monkeypatch):
    import tg_payment_monitor.monitor as module
    monkeypatch.setattr(module, "provider_for", lambda settings, wallet, client: FakeProvider())
    attempts = []
    async def notify(tx):
        attempts.append(tx)
        if len(attempts) == 1:
            raise RuntimeError("temporary Telegram failure")
    monitor = PaymentMonitor(settings(tmp_path), on_transaction=notify)
    async def run():
        await monitor.poll_once()
        await monitor.poll_once()
    asyncio.run(run())
    assert len(attempts) == 2


async def _remember(items, value):
    items.append(value)
