import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_monitor import settings
from tg_payment_monitor.config import ConfigError, Settings
from tg_payment_monitor.models import IncomingTransaction
from tg_payment_monitor.monitor import PaymentMonitor
from tg_payment_monitor.storage import MonitorStore
from tg_payment_monitor.telegram import TelegramMonitor


class PrivateMessage:
    def __init__(self, text, *, user=1, chat=1, kind="private"):
        self.text = text
        self.from_user = SimpleNamespace(id=user) if user is not None else None
        self.chat = SimpleNamespace(id=chat, type=kind)
        self.answers = []

    async def answer(self, text, **kwargs):
        self.answers.append((text, kwargs))


def monitor(tmp_path):
    config = replace(settings(tmp_path), telegram_admin_chat_id=1,
                     telegram_bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ_fixture")
    bot = TelegramMonitor(config)
    bot.monitor = SimpleNamespace(store=MonitorStore(tmp_path / "telegram.sqlite3"))
    return bot


def callback(bot, name):
    return next(handler.callback for handler in bot.router.message.handlers if handler.callback.__name__ == name)


@pytest.mark.parametrize(("user", "chat", "kind"), [
    (1, -100, "group"), (1, -100, "supergroup"), (1, -100, "channel"),
    (1, 2, "private"), (2, 1, "private"), (None, 1, "private"), (2, 2, "private"),
])
def test_all_commands_reject_unapproved_user_or_chat(tmp_path, user, chat, kind):
    bot = monitor(tmp_path)
    # No monitor attributes are available: an unauthorized handler must return
    # before accessing balances, queues, provider status or polling.
    bot.monitor = None

    async def run():
        try:
            for handler in bot.router.message.handlers:
                message = PrivateMessage("/recover secret-key", user=user, chat=chat, kind=kind)
                await handler.callback(message)
                assert message.answers == []
        finally:
            await bot.bot.session.close()
    asyncio.run(run())


def test_uncertain_shows_full_key_and_recover_reports_actual_transition(tmp_path):
    bot = monitor(tmp_path)
    now = datetime.now(timezone.utc)
    tx = IncomingTransaction("wallet", "ethereum", "USDT", "0x" + "a" * 64, Decimal("3.12"),
                             12, now, event_id="17")
    store = bot.monitor.store
    store.record_transaction(tx)
    store.mark_uncertain(tx.key)

    async def run():
        try:
            message = PrivateMessage("/uncertain")
            await callback(bot, "uncertain")(message)
            assert f"/recover {tx.key}" in message.answers[1][0]
            assert "delivery may already have succeeded" in message.answers[0][0]
            for key, expected in [(tx.key, "Recovery queued"), (tx.key, "Recovery not queued"),
                                  ("missing", "Recovery not queued")]:
                reply = PrivateMessage(f"/recover {key}")
                await callback(bot, "recover")(reply)
                assert reply.answers[0][0].startswith(expected)
            assert store.uncertain_notifications() == 0
            assert store.unnotified_transactions()[0].key == tx.key
        finally:
            await bot.bot.session.close()
    asyncio.run(run())


def test_uncertain_paginates_and_refunded_operations_cannot_be_recovered(tmp_path):
    bot = monitor(tmp_path)
    store = bot.monitor.store
    for index in range(6):
        tx = IncomingTransaction("wallet", "donatepay", "RUB", str(index), Decimal("1"), 1,
                                 datetime.now(timezone.utc))
        store.record_transaction(tx)
        store.mark_uncertain(tx.key)
    store.record_transaction(replace(tx, status="refunded"))
    assert store.recover_uncertain(tx.key) is False
    assert len(store.uncertain_transactions()) == 5
    assert [item.key for item in store.uncertain_transactions(offset=5)] == [tx.key]

    async def run():
        try:
            page = PrivateMessage("/uncertain 2")
            await callback(bot, "uncertain")(page)
            assert len(page.answers) == 2
            assert tx.key in page.answers[1][0]
            invalid = PrivateMessage("/uncertain 0")
            await callback(bot, "uncertain")(invalid)
            assert invalid.answers[0][0].startswith("Usage:")
        finally:
            await bot.bot.session.close()
    asyncio.run(run())


def test_group_notification_destination_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="private Telegram chat"):
        TelegramMonitor(settings(tmp_path))


def test_ping_does_not_require_monitor_state(tmp_path):
    bot = monitor(tmp_path)
    bot.monitor = None

    async def run():
        try:
            message = PrivateMessage("/ping")
            await callback(bot, "ping")(message)
            assert message.answers == [("pong", {})]
        finally:
            await bot.bot.session.close()
    asyncio.run(run())


def test_health_reports_starting_without_provider_requests(tmp_path):
    bot = monitor(tmp_path)
    bot.monitor = PaymentMonitor(bot.settings, store=MonitorStore(tmp_path / "health.sqlite3"))

    async def run():
        try:
            message = PrivateMessage("/health")
            await callback(bot, "health")(message)
            assert "Service: STARTING" in message.answers[0][0]
            assert "SQLite: OK" in message.answers[0][0]
            assert "Available sources: 0/1" in message.answers[0][0]
        finally:
            await bot.bot.session.close()
    asyncio.run(run())


def test_health_marks_stale_poll_heartbeat_unhealthy(tmp_path):
    bot = monitor(tmp_path)
    payment = PaymentMonitor(bot.settings, store=MonitorStore(tmp_path / "heartbeat.sqlite3"))
    old = datetime.now(timezone.utc) - timedelta(seconds=payment.heartbeat_timeout_seconds + 1)
    payment.last_poll_started_at = old
    payment.last_poll_finished_at = old
    payment._poll_started_monotonic = payment._started_monotonic - payment.heartbeat_timeout_seconds - 1
    payment._poll_finished_monotonic = payment._started_monotonic - payment.heartbeat_timeout_seconds - 1
    bot.monitor = payment

    async def run():
        try:
            message = PrivateMessage("/health")
            await callback(bot, "health")(message)
            assert "Service: UNHEALTHY" in message.answers[0][0]
            assert "heartbeat: UNHEALTHY" in message.answers[0][0]
        finally:
            await bot.bot.session.close()
    asyncio.run(run())


def test_health_returns_na_when_sqlite_queue_queries_fail(tmp_path):
    bot = monitor(tmp_path)
    payment = PaymentMonitor(bot.settings, store=MonitorStore(tmp_path / "broken.sqlite3"))

    class BrokenStore:
        def healthcheck(self):
            raise OSError("database unavailable")
        def pending_notifications(self):
            raise OSError("database unavailable")
        def uncertain_notifications(self):
            raise OSError("database unavailable")

    payment.store = BrokenStore()
    bot.monitor = payment

    async def run():
        try:
            message = PrivateMessage("/health")
            await callback(bot, "health")(message)
            assert "SQLite: FAILED" in message.answers[0][0]
            assert "Pending notifications: N/A" in message.answers[0][0]
            assert "Uncertain delivery: N/A" in message.answers[0][0]
            assert "Service: UNHEALTHY" in message.answers[0][0]
        finally:
            await bot.bot.session.close()
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["pending_notifications", "uncertain_notifications"])
def test_health_catches_queue_failure_after_successful_sqlite_probe(tmp_path, monkeypatch, failure):
    bot = monitor(tmp_path)
    payment = PaymentMonitor(bot.settings)
    def broken():
        raise OSError("private database details")
    monkeypatch.setattr(payment.store, failure, broken)
    bot.monitor = payment

    async def run():
        try:
            message = PrivateMessage("/health")
            await callback(bot, "health")(message)
            text = message.answers[0][0]
            assert "Service: UNHEALTHY" in text
            assert "SQLite: FAILED" in text
            assert "Pending notifications: N/A" in text
            assert "Uncertain delivery: N/A" in text
            assert "private database details" not in text
        finally:
            await bot.bot.session.close()
    asyncio.run(run())


@pytest.mark.parametrize(("scenario", "expected"), [
    ("healthy", "HEALTHY"), ("degraded", "DEGRADED"),
    ("first_hang", "UNHEALTHY"), ("later_hang", "UNHEALTHY"),
    ("never_started", "UNHEALTHY"), ("failed", "UNHEALTHY"),
])
def test_health_uses_monotonic_lifecycle_and_current_sources(tmp_path, monkeypatch, scenario, expected):
    import tg_payment_monitor.monitor as module
    clock = [1000.0]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    bot = monitor(tmp_path)
    bot.settings = replace(bot.settings, wallets=(bot.settings.wallets[0],
                                                 replace(bot.settings.wallets[0], id="other")))
    payment = PaymentMonitor(bot.settings)
    bot.monitor = payment
    payment._poll = AsyncMock(return_value=[])

    async def run():
        hung = None
        entered = asyncio.Event()
        try:
            if scenario not in {"first_hang", "never_started"}:
                await payment.poll_once()
            payment.provider_health = {wallet.id: {"status": "active"} for wallet in bot.settings.wallets}
            if scenario == "degraded":
                payment.provider_health["other"] = {"status": "rate_limited"}
            if scenario in {"first_hang", "later_hang"}:
                async def hang():
                    entered.set()
                    await asyncio.Event().wait()
                payment._poll = hang
                hung = asyncio.create_task(payment.poll_once())
                await entered.wait()
                clock[0] += payment.poll_timeout_seconds + 1
            if scenario == "never_started":
                clock[0] += payment.poll_timeout_seconds + 1
            if scenario == "failed":
                payment._poll = AsyncMock(side_effect=RuntimeError("private error"))
                with pytest.raises(RuntimeError):
                    await payment.poll_once()
            message = PrivateMessage("/health")
            await callback(bot, "health")(message)
            text = message.answers[0][0]
            assert f"Service: {expected}\n" in text
            assert "private error" not in text
            if scenario == "failed":
                assert "Last cycle error: RuntimeError" in text
        finally:
            if hung:
                hung.cancel()
                await asyncio.gather(hung, return_exceptions=True)
            await bot.bot.session.close()
    asyncio.run(run())


def test_refresh_reports_busy_without_starting_second_poll(tmp_path):
    bot = monitor(tmp_path)
    bot.monitor = SimpleNamespace(poll_running=True)

    async def run():
        try:
            message = PrivateMessage("/refresh")
            await callback(bot, "refresh")(message)
            assert message.answers[0][0].startswith("Refresh already running")
        finally:
            await bot.bot.session.close()
    asyncio.run(run())


def test_refresh_overlap_keeps_supervised_polling_alive(tmp_path, monkeypatch):
    import tg_payment_monitor.telegram as module
    bot = monitor(tmp_path)
    payment = PaymentMonitor(replace(bot.settings, poll_interval_seconds=0.01))
    entered = asyncio.Event()
    release = asyncio.Event()
    resumed = asyncio.Event()
    overlap = asyncio.Event()
    calls = 0

    async def poll():
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
        else:
            resumed.set()
            payment.stop()
        return []

    async def telegram_polling(*args, **kwargs):
        assert kwargs["allowed_updates"] == ["message", "callback_query"]
        await resumed.wait()
        await payment._stop.wait()

    real_poll_once = payment.poll_once
    async def poll_once(**kwargs):
        if payment.poll_running:
            overlap.set()
        return await real_poll_once(**kwargs)

    payment._poll = poll
    payment.poll_once = poll_once
    bot.monitor = payment
    monkeypatch.setattr(module, "PaymentMonitor", lambda *args, **kwargs: payment)
    monkeypatch.setattr(bot.bot, "set_my_commands", AsyncMock())
    monkeypatch.setattr(bot.dispatcher, "start_polling", telegram_polling)

    async def run():
        refresh = asyncio.create_task(callback(bot, "refresh")(PrivateMessage("/refresh")))
        await entered.wait()
        supervisor = asyncio.create_task(bot.run())
        try:
            await asyncio.wait_for(overlap.wait(), timeout=2)
            assert not supervisor.done()
            release.set()
            await refresh
            await asyncio.wait_for(resumed.wait(), timeout=2)
            await asyncio.wait_for(supervisor, timeout=2)
            assert calls == 2
            assert payment.last_poll_finished_at is not None
        finally:
            release.set()
            for task in (refresh, supervisor):
                task.cancel()
            await asyncio.gather(refresh, supervisor, return_exceptions=True)
            await bot.bot.session.close()
    asyncio.run(run())


def test_balance_marks_old_snapshot_stale(tmp_path):
    bot = monitor(tmp_path)
    store = MonitorStore(tmp_path / "balance.sqlite3")
    old = datetime.now(timezone.utc).replace(year=2020)
    from tg_payment_monitor.models import WalletSnapshot
    store.update_balance(WalletSnapshot("wallet", "bitcoin", "BTC", Decimal("1.5"), old))
    bot.monitor = SimpleNamespace(store=store)

    async def run():
        try:
            message = PrivateMessage("/balance")
            await callback(bot, "balance")(message)
            assert "STALE" in message.answers[0][0]
            assert "observed" in message.answers[0][0]
        finally:
            await bot.bot.session.close()
    asyncio.run(run())


@pytest.mark.parametrize(("chat", "admins"), [("-100", "1"), ("1", "2")])
def test_config_rejects_non_private_or_unapproved_notification_destination(tmp_path, chat, admins):
    with pytest.raises(ConfigError, match="private chat ID"):
        Settings._build(
            {"wallets": [{"id": "btc", "provider": "bitcoin", "address": "fixture"}]},
            {"TELEGRAM_ADMIN_CHAT_ID": chat, "TELEGRAM_ADMIN_USER_IDS": admins}, tmp_path,
        )
