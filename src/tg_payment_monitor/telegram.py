from __future__ import annotations

import asyncio
import html
from datetime import datetime, timezone
from decimal import Decimal, localcontext

from aiogram import Bot, Dispatcher, Router
from aiogram.exceptions import TelegramNetworkError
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
    return f"{number or '0'} {html.escape(asset)}"


def _when(tx: IncomingTransaction) -> str:
    return tx.occurred_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _total_lines(items: list[IncomingTransaction]) -> str:
    totals: dict[str, Decimal] = {}
    with localcontext(prec=120):
        for item in items:
            totals[item.asset] = totals.get(item.asset, Decimal(0)) + item.amount
    return "\n".join(_money(value, asset) for asset, value in sorted(totals.items()))


class TelegramMonitor:
    def __init__(self, settings: Settings):
        if settings.telegram_admin_chat_id <= 0 or settings.telegram_admin_chat_id not in settings.telegram_admin_user_ids:
            raise ValueError("Configure the owner's private Telegram chat and include its ID in the admin allowlist")
        self.settings = settings
        self.bot = Bot(settings.telegram_bot_token)
        self.dispatcher = Dispatcher()
        self.router = Router()
        self.lock = InstanceLock(settings.database_path)
        self._register_handlers()

    def _authorized(self, message: Message) -> bool:
        return bool(
            message.chat.type == "private"
            and message.chat.id == self.settings.telegram_admin_chat_id
            and message.from_user
            and message.from_user.id in self.settings.telegram_admin_user_ids
            and message.from_user.id == message.chat.id
        )

    def _register_handlers(self) -> None:
        @self.router.message(Command("balance"))
        async def balance(message: Message):
            if not self._authorized(message): return
            snapshots = self.monitor.store.balances()
            latest = {item.wallet_id: item for item in snapshots}
            lines = ["<b>Last known balances</b>"]
            for source in self.settings.wallets:
                item = latest.get(source.id)
                if item and item.balance is not None:
                    value = _money(item.balance, item.asset)
                elif not source.enabled:
                    value = "disabled"
                else:
                    value = "unavailable"
                lines.append(f"{html.escape(source.id)}: {value}")
            await message.answer("\n".join(lines), parse_mode="HTML")

        @self.router.message(Command("income"))
        async def income(message: Message):
            if not self._authorized(message): return
            items = self.monitor.store.recent_transactions(20)
            lines = [f"{html.escape(item.wallet_id)}: {_money(item.amount, item.asset)} · "
                     f"{_when(item)} · {html.escape(item.status)} · <code>{html.escape(item.tx_id[:16])}</code>"
                     for item in items]
            await message.answer("<b>Recent incoming transfers and donations</b>\n" + ("\n".join(lines) or "No operations recorded."), parse_mode="HTML")

        @self.router.message(Command("today"))
        async def today(message: Message):
            if not self._authorized(message): return
            start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
            items = self.monitor.store.transactions_since(start)
            await message.answer("<b>Today (UTC)</b>\n" + (_total_lines(items) or "No confirmed receipts today."), parse_mode="HTML")

        @self.router.message(Command("month"))
        async def month(message: Message):
            if not self._authorized(message): return
            now = datetime.now(timezone.utc)
            start = (now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)).isoformat()
            items = self.monitor.store.transactions_since(start)
            await message.answer("<b>This month (UTC)</b>\n" + (_total_lines(items) or "No confirmed receipts this month."), parse_mode="HTML")

        @self.router.message(Command("status"))
        async def status(message: Message):
            if not self._authorized(message): return
            health = self.monitor.provider_health
            lines = [f"<b>{html.escape(self.settings.bot_name)}</b>", f"Configured sources: {len(self.settings.wallets)}. Poll interval: {self.settings.poll_interval_seconds}s.", f"Uncertain notifications: {self.monitor.store.uncertain_notifications()}"]
            for wallet in self.settings.wallets:
                item = health.get(wallet.id)
                if not wallet.enabled:
                    lines.append(f"{html.escape(wallet.id)}: disabled")
                elif self.settings.missing_provider_settings(wallet):
                    lines.append(f"{html.escape(wallet.id)}: not configured")
                elif not item:
                    lines.append(f"{html.escape(wallet.id)}: awaiting first poll")
                elif item.get("status") == "active":
                    lines.append(f"{html.escape(wallet.id)}: OK, last success {html.escape(str(item.get('last_success')))}")
                else:
                    status = str(item.get("status") or "unavailable").replace("_", " ")
                    lines.append(f"{html.escape(wallet.id)}: {html.escape(status)} · {html.escape(str(item.get('error') or 'unknown'))}")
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
            if self.monitor.store.recover_uncertain(parts[1].strip()):
                await message.answer("Recovery queued for the next poll.")
            else:
                await message.answer("Recovery not queued. The key was not found or the operation is not an eligible uncertain notification. Use /uncertain.")

        @self.router.message(Command("uncertain"))
        async def uncertain(message: Message):
            if not self._authorized(message): return
            parts = (message.text or "").split()
            try:
                page = int(parts[1]) if len(parts) == 2 else 1
                if len(parts) > 2 or not 1 <= page <= 1_000_000:
                    raise ValueError
            except ValueError:
                await message.answer("Usage: /uncertain [PAGE], from 1 to 1000000.")
                return
            items = self.monitor.store.uncertain_transactions(limit=5, offset=(page - 1) * 5)
            if not items:
                await message.answer("No uncertain notifications on this page.")
                return
            await message.answer(
                f"Uncertain notifications, page {page}. Check Telegram history before recovery: "
                "delivery may already have succeeded. Each full recovery command follows. "
                f"Next page: /uncertain {page + 1}"
            )
            for item in items:
                await message.answer(
                    f"{html.escape(item.wallet_id)} · {_money(item.amount, item.asset)} · {_when(item)}\n"
                    f"Status: {html.escape(item.status)}\n<code>/recover {html.escape(item.key)}</code>",
                    parse_mode="HTML",
                )

        @self.router.message(Command("start", "help"))
        async def help_message(message: Message):
            if not self._authorized(message): return
            await message.answer("Commands: /balance, /income, /today, /month, /status, /refresh, /uncertain [PAGE], /recover KEY")

        self.dispatcher.include_router(self.router)

    async def notify_transaction(self, tx: IncomingTransaction) -> None:
        category = "New donation" if tx.provider in {"donatepay", "donationalerts"} else "New incoming transfer"
        text = (f"<b>{category}</b>\n<b>{_money(tx.amount, tx.asset)}</b>\n"
                f"Source: {html.escape(tx.wallet_id)} ({html.escape(tx.provider)})\n"
                f"Received: {_when(tx)}\nStatus: {html.escape(tx.status)}\n"
                f"Operation: <code>{html.escape(tx.tx_id)}</code>")
        if tx.net is not None:
            text += f"\nNet: {_money(tx.net, tx.asset)}"
        if tx.fee is not None:
            text += f"\nFee: {_money(tx.fee, tx.asset)}"
        if tx.explorer_url: text += f"\n<a href=\"{html.escape(tx.explorer_url, quote=True)}\">Open transaction</a>"
        try:
            await self.bot.send_message(self.settings.telegram_admin_chat_id, text, parse_mode="HTML", disable_web_page_preview=True)
        except TelegramNetworkError:
            raise TimeoutError("Telegram delivery is uncertain") from None

    async def run(self) -> None:
        self.lock.acquire()
        try:
            self.monitor = PaymentMonitor(self.settings, on_transaction=self.notify_transaction)
        except BaseException:
            self.lock.release()
            await self.bot.session.close()
            raise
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
