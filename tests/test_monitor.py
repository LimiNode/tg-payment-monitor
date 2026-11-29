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
from tg_payment_monitor.storage import InstanceLock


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


def test_reports_use_occurrence_time_not_discovery_time(tmp_path):
    store = MonitorStore(tmp_path / "db.sqlite3")
    occurred = datetime(2020, 1, 1, tzinfo=timezone.utc)
    discovered = datetime(2026, 11, 29, tzinfo=timezone.utc)
    tx = IncomingTransaction("wallet", "bitcoin", "BTC", "old", Decimal("0.1"), 3, occurred, discovered)
    assert store.record_transaction(tx)
    assert store.transactions_since("2026-01-01T00:00:00+00:00") == []
    assert store.transactions_since("2019-01-01T00:00:00+00:00")[0].occurred_at == occurred


def test_uncertain_notification_is_not_replayed_automatically(tmp_path, monkeypatch):
    import tg_payment_monitor.monitor as module
    monkeypatch.setattr(module, "provider_for", lambda settings, wallet, client: FakeProvider())
    attempts = []
    async def notify(tx):
        attempts.append(tx)
        raise TimeoutError("response lost")
    monitor = PaymentMonitor(settings(tmp_path), on_transaction=notify)
    async def run():
        await monitor.poll_once()
        await monitor.poll_once()
    asyncio.run(run())
    assert len(attempts) == 1
    assert monitor.store.unnotified_transactions() == []


def test_sending_notification_becomes_uncertain_after_restart(tmp_path):
    path = tmp_path / "db.sqlite3"
    store = MonitorStore(path)
    now = datetime.now(timezone.utc)
    tx = IncomingTransaction("wallet", "bitcoin", "BTC", "restart", Decimal("0.1"), 1, now)
    assert store.record_transaction(tx)
    store.mark_sending(tx.key)

    reopened = MonitorStore(path)
    assert reopened.uncertain_notifications() == 1
    assert reopened.unnotified_transactions() == []
    reopened.recover_uncertain(tx.key)
    assert reopened.unnotified_transactions()[0].tx_id == "restart"


def test_database_instance_lock_rejects_competing_process(tmp_path):
    first = InstanceLock(tmp_path / "monitor.sqlite3")
    second = InstanceLock(tmp_path / "monitor.sqlite3")
    first.acquire()
    try:
        try:
            second.acquire()
        except RuntimeError:
            pass
        else:
            raise AssertionError("second instance acquired the database lock")
    finally:
        first.release()


def test_store_migrates_legacy_observed_timestamp_schema(tmp_path):
    import sqlite3
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE transactions (tx_key TEXT PRIMARY KEY, wallet_id TEXT, provider TEXT, asset TEXT, tx_id TEXT, amount TEXT, confirmations INTEGER, observed_at TEXT, explorer_url TEXT, is_test INTEGER, notified_at TEXT)")
        conn.execute("INSERT INTO transactions VALUES ('bitcoin:BTC:wallet:old','wallet','bitcoin','BTC','old','0.1',1,'2020-01-01T00:00:00+00:00','',0,NULL)")
        conn.commit()
    store = MonitorStore(path)
    items = store.recent_transactions()
    assert items[0].occurred_at.year == 2020
    assert items[0].first_seen_at.year == 2020


async def _remember(items, value):
    items.append(value)
