from __future__ import annotations

import asyncio
import html
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from aiogram import Bot, Dispatcher, Router
from aiogram.filters import Command
from aiogram.types import Message

from .config import Settings
from .models import IncomingTransaction
from .monitor import PaymentMonitor
from .storage import InstanceLock


def _money(value: Decimal, asset: str) -> str:
    number = format(value, "f")
    if "." in number:
        number = number.rstrip("0").rstrip(".")
    return f"{number or '0'} {asset}"


class TelegramMonitor:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.bot = Bot(settings.telegram_bot_token)
        self.dispatcher = Dispatcher()
        self.router = Router()
        self.monitor = PaymentMonitor(settings, on_transaction=self.notify_transaction)
        self.lock = InstanceLock(settings.database_path)
        self._register_handlers()

    def _authorized(self, message: Message) -> bool:
        return bool(message.from_user and message.from_user.id in self.settings.telegram_admin_user_ids)

    def _register_handlers(self) -> None:
        @self.router.message(Command("balance"))
        async def balance(message: Message):
            if not self._authorized(message): return
            snapshots = self.monitor.store.balances()
            if not snapshots:
                await message.answer("No balance data yet. Use /refresh.")
                return
            await message.answer("<b>Balances</b>\n" + "\n".join(f"{html.escape(item.wallet_id)}: <b>{_money(item.balance, item.asset)}</b>" for item in snapshots), parse_mode="HTML")

        @self.router.message(Command("income"))
        async def income(message: Message):
            if not self._authorized(message): return
            items = self.monitor.store.recent_transactions(20)
            await message.answer("<b>Recent income</b>\n" + ("\n".join(f"{html.escape(item.asset)} +{_money(item.amount, item.asset)} · <code>{html.escape(item.tx_id[:16])}</code>" for item in items) or "No income recorded."), parse_mode="HTML")

        @self.router.message(Command("today"))
        async def today(message: Message):
            if not self._authorized(message): return
            start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
            items = self.monitor.store.transactions_since(start)
            await message.answer("<b>Today</b>\n" + ("\n".join(f"{item.asset}: +{_money(item.amount, item.asset)}" for item in items) or "No income recorded today."), parse_mode="HTML")

        @self.router.message(Command("month"))
        async def month(message: Message):
            if not self._authorized(message): return
            now = datetime.now(timezone.utc)
            start = (now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)).isoformat()
            items = self.monitor.store.transactions_since(start)
            totals: dict[str, Decimal] = {}
            for item in items: totals[item.asset] = totals.get(item.asset, Decimal(0)) + item.amount
            await message.answer("<b>This month</b>\n" + ("\n".join(f"{asset}: +{_money(value, asset)}" for asset, value in totals.items()) or "No income recorded this month."), parse_mode="HTML")

        @self.router.message(Command("status"))
        async def status(message: Message):
            if not self._authorized(message): return
            health = self.monitor.provider_health
            lines = [f"<b>{html.escape(self.settings.bot_name)}</b>", f"Monitoring {len(self.settings.wallets)} configured wallet(s). Poll interval: {self.settings.poll_interval_seconds}s.", f"Uncertain notifications: {self.monitor.store.uncertain_notifications()}"]
            for wallet in self.settings.wallets:
                item = health.get(wallet.id)
                if not item:
                    lines.append(f"{html.escape(wallet.id)}: not polled")
                elif item.get("ok"):
                    lines.append(f"{html.escape(wallet.id)}: OK, last success {html.escape(str(item.get('last_success')))}")
                else:
                    lines.append(f"{html.escape(wallet.id)}: ERROR, {html.escape(str(item.get('error') or 'unknown'))}")
            await message.answer("\n".join(lines), parse_mode="HTML")

        @self.router.message(Command("refresh"))
        async def refresh(message: Message):
            if not self._authorized(message): return
            found = await self.monitor.poll_once()
            await message.answer(f"Refresh complete. New transactions: {len(found)}.")

        @self.router.message(Command("recover"))
        async def recover(message: Message):
            if not self._authorized(message): return
            parts = (message.text or "").split(maxsplit=1)
            if len(parts) != 2:
                await message.answer("Usage: /recover PROVIDER:ASSET:WALLET:TX_ID[:EVENT_ID]")
                return
            self.monitor.store.recover_uncertain(parts[1].strip())
            await message.answer("Recovery queued for the next poll.")

        @self.router.message(Command("start", "help"))
        async def help_message(message: Message):
            if not self._authorized(message): return
            await message.answer("Commands: /balance, /income, /today, /month, /status, /refresh, /recover")

        self.dispatcher.include_router(self.router)

    async def notify_transaction(self, tx: IncomingTransaction) -> None:
        text = f"● <b>New incoming payment</b>\n<b>{html.escape(tx.asset)}</b>\n<b>+{_money(tx.amount, tx.asset)}</b>\nWallet: {html.escape(tx.wallet_id)}\nConfirmations: {tx.confirmations}"
        if tx.explorer_url: text += f"\n<a href=\"{html.escape(tx.explorer_url, quote=True)}\">Open transaction</a>"
        await self.bot.send_message(self.settings.telegram_admin_chat_id, text, parse_mode="HTML", disable_web_page_preview=True)

    async def run(self) -> None:
        self.lock.acquire()
        monitor_task = asyncio.create_task(self.monitor.run(), name="payment-monitor")
        polling_task = asyncio.create_task(self.dispatcher.start_polling(self.bot, allowed_updates=["message"]), name="telegram-polling")
        try:
            done, pending = await asyncio.wait({monitor_task, polling_task}, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task.cancelled():
                    continue
                error = task.exception()
                if error:
                    raise error
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            self.monitor.stop()
            for task in (monitor_task, polling_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(monitor_task, polling_task, return_exceptions=True)
            await self.bot.session.close()
            self.lock.release()
