import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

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
