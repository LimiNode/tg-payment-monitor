from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from tg_payment_monitor.config import Settings, Wallet
from tg_payment_monitor.models import IncomingTransaction, WalletSnapshot
from tg_payment_monitor.monitor import PaymentMonitor, PollAlreadyRunning
from tg_payment_monitor.storage import MonitorStore
from tg_payment_monitor.storage import InstanceLock


def settings(tmp_path: Path) -> Settings:
    return Settings(instance_name="test", bot_name="Treasury", telegram_bot_token="token", telegram_admin_chat_id=-100, telegram_admin_user_ids=(1,), database_path=str(tmp_path / "monitor.sqlite3"), poll_interval_seconds=60, request_timeout_seconds=10, wallets=(Wallet("wallet", "bitcoin", "address", "BTC"),), bitcoin_api_url="http://bitcoin", ethereum_api_url="http://eth", ethereum_api_key="", tron_api_url="http://tron", tron_api_key="")


class FakeProvider:
    async def read(self, wallet, *, checkpoint=None):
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
    monitor = PaymentMonitor(replace(settings(tmp_path), initial_sync_mode="backfill"), on_transaction=lambda tx: _remember(seen, tx))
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
    monitor = PaymentMonitor(replace(settings(tmp_path), initial_sync_mode="backfill"), on_transaction=notify)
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
    monitor = PaymentMonitor(replace(settings(tmp_path), initial_sync_mode="backfill"), on_transaction=notify)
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


def test_baseline_suppresses_history_across_restart(tmp_path, monkeypatch):
    import tg_payment_monitor.monitor as module
    monkeypatch.setattr(module, "provider_for", lambda settings, wallet, client: FakeProvider())
    seen = []
    for _ in range(2):
        monitor = PaymentMonitor(settings(tmp_path), on_transaction=lambda tx: _remember(seen, tx))
        assert asyncio.run(monitor.poll_once()) == []
        assert len(monitor.store.recent_transactions()) == 1
    assert seen == []


def test_source_returning_after_initial_outage_establishes_silent_baseline(tmp_path, monkeypatch):
    import tg_payment_monitor.monitor as module
    now = datetime.now(timezone.utc)
    calls = 0

    class FlakyProvider:
        async def read(self, wallet, *, checkpoint=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                from tg_payment_monitor.providers import ProviderError
                raise ProviderError("Temporary outage", status="unavailable")
            return WalletSnapshot(wallet.id, wallet.provider, wallet.asset, Decimal("2"), now), [
                IncomingTransaction(wallet.id, wallet.provider, wallet.asset, "old", Decimal("1"), 1, now)
            ]

    seen = []
    monkeypatch.setattr(module, "provider_for", lambda settings, wallet, client: FlakyProvider())
    monitor = PaymentMonitor(settings(tmp_path), on_transaction=lambda tx: _remember(seen, tx))
    assert asyncio.run(monitor.poll_once()) == []
    assert asyncio.run(monitor.poll_once()) == []
    assert seen == []
    assert monitor.provider_health["wallet"]["baseline"] is True


def test_legacy_cursor_only_notifies_receipts_after_last_poll(tmp_path, monkeypatch):
    import tg_payment_monitor.monitor as module
    before = datetime(2026, 12, 11, tzinfo=timezone.utc)
    checkpoint = datetime(2026, 12, 12, tzinfo=timezone.utc)
    after = datetime(2026, 12, 13, tzinfo=timezone.utc)

    class FullRescan:
        async def read(self, wallet, *, checkpoint=None):
            assert checkpoint == "2026-12-12T00:00:00+00:00"
            items = [IncomingTransaction(wallet.id, "bitcoin", "BTC", id, Decimal("1"), 3, at)
                     for id, at in [("before", before), ("after", after)]]
            return WalletSnapshot(wallet.id, "bitcoin", "BTC", Decimal("2"), after, "block:123"), items

    monkeypatch.setattr(module, "provider_for", lambda settings, wallet, client: FullRescan())
    monitor = PaymentMonitor(settings(tmp_path))
    monitor.store.set_checkpoint("wallet", "bitcoin", checkpoint.isoformat())
    assert [tx.tx_id for tx in asyncio.run(monitor.poll_once())] == ["after"]
    assert [tx.tx_id for tx in monitor.store.unnotified_transactions()] == ["after"]
    assert monitor.store.checkpoint("wallet") == "block:123"


def test_refund_cancels_pending_delivery_and_excludes_amount_from_reports(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    store = MonitorStore(path)
    now = datetime(2026, 12, 12, tzinfo=timezone.utc)
    snapshot = WalletSnapshot("donations", "donatepay", "RUB", Decimal("19.75"), now)
    donation = IncomingTransaction("donations", "donatepay", "RUB", "10", Decimal("20.00"), 1, now,
                                   net=Decimal("19.75"), fee=Decimal(".25"))
    assert store.record_poll(snapshot, [donation], confirmations=1, baseline=False) == [donation]
    reopened = MonitorStore(path)
    assert reopened.unnotified_transactions()[0].net == Decimal("19.75")
    assert reopened.record_poll(snapshot, [replace(donation, status="refunded")], confirmations=1, baseline=False) == []
    assert reopened.record_poll(snapshot, [donation], confirmations=1, baseline=False) == []
    assert reopened.unnotified_transactions() == []
    assert reopened.transactions_since(now.isoformat()) == []
    assert reopened.recent_transactions()[0].status == "refunded"


def test_waiting_event_becomes_notifyable_without_collapsing_other_logs(tmp_path):
    store = MonitorStore(tmp_path / "ledger.sqlite3")
    now = datetime(2026, 12, 12, tzinfo=timezone.utc)
    snapshot = WalletSnapshot("wallet", "ethereum", "USDT", Decimal("2"), now, "chain-cursor")
    item = IncomingTransaction("wallet", "ethereum", "USDT", "hash", Decimal("1"), 1, now, event_id="0:log")
    assert store.record_poll(snapshot, [item], confirmations=3, baseline=False) == []
    assert store.transactions_since(now.isoformat()) == []
    assert store.checkpoint("wallet") == "chain-cursor"
    fresh = replace(item, confirmations=3)
    other = replace(fresh, event_id="1")
    assert store.record_poll(snapshot, [fresh, other], confirmations=3, baseline=False) == [fresh, other]
    assert {tx.key for tx in store.unnotified_transactions()} == {fresh.key, other.key}


def test_baseline_waits_for_confirmations_and_stays_silent(tmp_path):
    store = MonitorStore(tmp_path / "ledger.sqlite3")
    now = datetime(2026, 12, 12, tzinfo=timezone.utc)
    snapshot = WalletSnapshot("wallet", "bitcoin", "BTC", Decimal("1"), now)
    item = IncomingTransaction("wallet", "bitcoin", "BTC", "hash", Decimal("1"), 1, now)
    assert store.record_poll(snapshot, [item], confirmations=3, baseline=True) == []
    assert store.transactions_since(now.isoformat()) == []
    assert store.record_poll(snapshot, [replace(item, confirmations=3)], confirmations=3, baseline=False) == []
    assert len(store.transactions_since(now.isoformat())) == 1
    assert store.unnotified_transactions() == []


def test_legacy_token_row_matches_one_event_without_replaying_it(tmp_path):
    store = MonitorStore(tmp_path / "ledger.sqlite3")
    now = datetime(2026, 12, 12, tzinfo=timezone.utc)
    snapshot = WalletSnapshot("wallet", "tron", "USDT", Decimal("8"), now)
    old = IncomingTransaction("wallet", "tron", "USDT", "hash", Decimal("4"), 1, now)
    store.record_transaction(old)
    store.mark_notified(old.key)
    one, two = replace(old, event_id="0"), replace(old, event_id="1")
    assert store.record_poll(snapshot, [one, two], confirmations=1, baseline=False) == [two]
    assert {item.key for item in store.recent_transactions()} == {one.key, two.key}


def test_provider_failure_keeps_cursor_balance_and_secrets_out_of_logs(tmp_path, monkeypatch, caplog):
    import tg_payment_monitor.monitor as module
    from tg_payment_monitor.providers import ProviderError

    class Unavailable:
        async def read(self, wallet, *, checkpoint=None):
            try:
                raise ValueError("private-api-token")
            except ValueError as exc:
                raise ProviderError("Rate limited", status="rate_limited") from exc

    monitor = PaymentMonitor(settings(tmp_path))
    old = WalletSnapshot("wallet", "bitcoin", "BTC", Decimal("42"), datetime(2020, 1, 1, tzinfo=timezone.utc))
    monitor.store.record_poll(old, [], confirmations=1, baseline=True)
    monkeypatch.setattr(module, "provider_for", lambda settings, wallet, client: Unavailable())
    async def run():
        await monitor.poll_once()
        await monitor.poll_once()
    asyncio.run(run())
    assert monitor.store.balances() == [old]
    assert monitor.store.checkpoint("wallet") == old.observed_at.isoformat()
    assert "private-api-token" not in caplog.text
    assert caplog.text.count("Rate limited") == 1
    assert monitor.provider_health["wallet"]["status"] == "rate_limited"


def test_poll_heartbeat_and_concurrent_refresh_guard(tmp_path, monkeypatch):
    import tg_payment_monitor.monitor as module
    entered = asyncio.Event()
    release = asyncio.Event()

    class SlowProvider:
        async def read(self, wallet, *, checkpoint=None):
            entered.set()
            await release.wait()
            now = datetime.now(timezone.utc)
            return WalletSnapshot(wallet.id, wallet.provider, wallet.asset, Decimal("1"), now), []

    monkeypatch.setattr(module, "provider_for", lambda settings, wallet, client: SlowProvider())
    monitor = PaymentMonitor(settings(tmp_path))

    async def run():
        first = asyncio.create_task(monitor.poll_once())
        await entered.wait()
        assert monitor.poll_running is True
        assert monitor.last_poll_started_at is not None
        try:
            await monitor.poll_once()
        except PollAlreadyRunning:
            pass
        else:
            raise AssertionError("concurrent poll was accepted")
        release.set()
        await first
        assert monitor.poll_running is False
        assert monitor.last_poll_finished_at is not None

    asyncio.run(run())


def test_scheduled_run_survives_manual_poll_overlap(tmp_path, monkeypatch):
    import tg_payment_monitor.monitor as module
    entered = asyncio.Event()
    release = asyncio.Event()

    class SlowProvider:
        async def read(self, wallet, *, checkpoint=None):
            entered.set()
            await release.wait()
            now = datetime.now(timezone.utc)
            return WalletSnapshot(wallet.id, wallet.provider, wallet.asset, Decimal("1"), now), []

    monkeypatch.setattr(module, "provider_for", lambda settings, wallet, client: SlowProvider())
    monitor = PaymentMonitor(settings(tmp_path))

    async def run():
        manual = asyncio.create_task(monitor.poll_once())
        await entered.wait()
        scheduled = asyncio.create_task(monitor.run())
        await asyncio.sleep(0)
        release.set()
        await manual
        monitor.stop()
        await asyncio.wait_for(scheduled, timeout=1)

    asyncio.run(run())


def test_retry_after_holds_all_sources_until_provider_cooldown_expires(tmp_path, monkeypatch):
    import tg_payment_monitor.monitor as module
    from tg_payment_monitor.providers import ProviderError
    clock = [1000.0]
    calls = []
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])

    class Provider:
        async def read(self, wallet, *, checkpoint=None):
            calls.append(wallet.id)
            if len(calls) == 1:
                raise ProviderError("Rate limited", status="rate_limited", retry_after=300)
            return WalletSnapshot(wallet.id, wallet.provider, wallet.asset, Decimal("1"),
                                  datetime.now(timezone.utc)), []

    monkeypatch.setattr(module, "provider_for", lambda *args: Provider())
    config = settings(tmp_path)
    monitor = PaymentMonitor(replace(config, wallets=(config.wallets[0],
                                                     replace(config.wallets[0], id="other"))))

    async def run():
        await monitor.poll_once()
        clock[0] += 299
        await monitor.poll_once()
        assert calls == ["wallet"]
        assert monitor.limited_seconds("bitcoin") == 1
        clock[0] += 1
        await monitor.poll_once()
        assert calls == ["wallet", "wallet", "other"]
        assert all(item["status"] == "active" for item in monitor.provider_health.values())
    asyncio.run(run())
