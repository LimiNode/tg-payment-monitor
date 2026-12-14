from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timezone
from decimal import Decimal, localcontext

from aiogram import Bot, Dispatcher, Router
from aiogram.exceptions import TelegramNetworkError
from aiogram.filters import Command
from aiogram.types import BotCommand, Message

from .config import Settings
from .models import IncomingTransaction
from .monitor import PaymentMonitor, PollAlreadyRunning
from .storage import InstanceLock

logger = logging.getLogger(__name__)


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


def _age(value: datetime | None) -> str:
    if value is None:
        return "never"
    seconds = max(0, int((datetime.now(timezone.utc) - value).total_seconds()))
    if seconds < 60:
        return f"{seconds}s ago"
    minutes, remainder = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {remainder}s ago"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m ago"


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
                    stale = (datetime.now(timezone.utc) - item.observed_at).total_seconds() > self.settings.poll_interval_seconds * 2
                    value += f" ({'STALE, ' if stale else ''}observed {_age(item.observed_at)})"
                elif not source.enabled:
                    value = "disabled"
                else:
                    value = "unavailable"
                if source.enabled and self.settings.balance_rpc_url(source):
                    rpc = self.monitor.balance_health.get(source.id, {})
                    value += "; RPC " + html.escape(str(rpc.get("status") or "awaiting first poll"))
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
            lines = [f"<b>{html.escape(self.settings.bot_name)}</b>",
                     f"Cycle: {html.escape(self.monitor.cycle_state)}. Poll interval: {self.settings.poll_interval_seconds}s.",
                     f"Last completed poll: {_age(self.monitor.last_poll_finished_at)}. New transactions: {self.monitor.last_poll_found}.",
                     f"Pending notifications: {self.monitor.store.pending_notifications()}. Uncertain: {self.monitor.store.uncertain_notifications()}"]
            for wallet in self.settings.wallets:
                item = health.get(wallet.id)
                if wallet.enabled and self.settings.balance_rpc_url(wallet):
                    rpc = self.monitor.balance_health.get(wallet.id, {})
                    lines.append(f"{html.escape(wallet.id)} RPC balance: {html.escape(str(rpc.get('status') or 'awaiting first poll'))}; last success {html.escape(str(rpc.get('last_success') or 'never'))}")
                if not wallet.enabled:
                    lines.append(f"{html.escape(wallet.id)}: disabled")
                elif self.settings.missing_provider_settings(wallet):
                    last = (item or {}).get("last_success") or "never"
                    lines.append(f"{html.escape(wallet.id)}: not configured; last success {html.escape(str(last))}")
                elif not item:
                    lines.append(f"{html.escape(wallet.id)}: awaiting first poll")
                elif item.get("status") == "active":
                    baseline = "baseline" if item.get("baseline") else "live"
                    lines.append(f"{html.escape(wallet.id)}: OK ({baseline}), last success {html.escape(str(item.get('last_success')))}")
                else:
                    status = str(item.get("status") or "unavailable").replace("_", " ")
                    last = item.get("last_success") or "never"
                    cooldown = item.get("rate_limit_seconds")
                    lines.append(f"{html.escape(wallet.id)}: {html.escape(status)}; last success {html.escape(str(last))}" + (f"; cooldown {cooldown}s" if cooldown else "") + f"; {html.escape(str(item.get('error') or 'unknown'))}")
            await message.answer("\n".join(lines), parse_mode="HTML")

        @self.router.message(Command("ping"))
        async def ping(message: Message):
            if not self._authorized(message): return
            await message.answer("pong")

        @self.router.message(Command("health"))
        async def health(message: Message):
            if not self._authorized(message): return
            try:
                database = self.monitor.store.healthcheck()
                pending = self.monitor.store.pending_notifications()
                uncertain = self.monitor.store.uncertain_notifications()
            except Exception:
                database = False
                pending = None
                uncertain = None
            enabled = [wallet for wallet in self.settings.wallets if wallet.enabled]
            active = sum(1 for wallet in enabled if self.monitor.provider_health.get(wallet.id, {}).get("status") == "active")
            limited = sum(1 for wallet in enabled if self.monitor.provider_health.get(wallet.id, {}).get("status") == "rate_limited")
            unavailable = sum(1 for wallet in enabled if self.monitor.provider_health.get(wallet.id, {}).get("status") in {"unavailable", "authorization_required", "not_configured"})
            heartbeat = self.monitor.heartbeat_status()
            rpc_sources = [wallet for wallet in enabled if self.settings.balance_rpc_url(wallet)]
            rpc_active = sum(1 for wallet in rpc_sources if self.monitor.balance_health.get(wallet.id, {}).get("status") == "active")
            if not database or heartbeat == "UNHEALTHY":
                overall = "UNHEALTHY"
            elif heartbeat == "STARTING":
                overall = "STARTING"
            elif unavailable == len(enabled) and enabled:
                overall = "UNHEALTHY"
            elif active != len(enabled) or rpc_active != len(rpc_sources) or not enabled or pending or uncertain:
                overall = "DEGRADED"
            else:
                overall = "HEALTHY"
            lines = [f"<b>{html.escape(self.settings.bot_name)}</b>",
                     f"Service: {overall}",
                     f"Uptime: {self.monitor.uptime_seconds}s",
                     f"SQLite: {'OK' if database else 'FAILED'}",
                     f"Cycle: {html.escape(self.monitor.cycle_state)}; heartbeat: {heartbeat}",
                     f"Last poll started: {_age(self.monitor.last_poll_started_at)}",
                     f"Last completed poll: {_age(self.monitor.last_poll_finished_at)}",
                     f"Last cycle error: {html.escape(self.monitor.last_poll_error or 'none')}",
                     f"Poll interval: {self.settings.poll_interval_seconds}s",
                     f"Available sources: {active}/{len(enabled)} (history)",
                     f"RPC balances: {rpc_active}/{len(rpc_sources)} available",
                     f"Rate limited: {limited}",
                     f"Unavailable: {unavailable}",
                     f"Pending notifications: {pending if pending is not None else 'N/A'}",
                     f"Uncertain delivery: {uncertain if uncertain is not None else 'N/A'}",
                     f"Overall state: {overall}"]
            await message.answer("\n".join(lines), parse_mode="HTML")

        @self.router.message(Command("refresh"))
        async def refresh(message: Message):
            if not self._authorized(message): return
            if self.monitor.poll_running:
                await message.answer("Refresh already running. No second poll was started.")
                return
            try:
                found = await self.monitor.poll_once()
            except PollAlreadyRunning:
                await message.answer("Refresh already running. No second poll was started.")
                return
            health = self.monitor.provider_health
            active = sum(1 for wallet in self.settings.wallets if wallet.enabled and health.get(wallet.id, {}).get("status") == "active")
            limited = sum(1 for wallet in self.settings.wallets if wallet.enabled and health.get(wallet.id, {}).get("status") == "rate_limited")
            unavailable = sum(1 for wallet in self.settings.wallets if wallet.enabled and health.get(wallet.id, {}).get("status") not in {"active", "rate_limited"})
            rpc_sources = [wallet for wallet in self.settings.wallets if wallet.enabled and self.settings.balance_rpc_url(wallet)]
            rpc_active = sum(1 for wallet in rpc_sources if self.monitor.balance_health.get(wallet.id, {}).get("status") == "active")
            rpc_summary = f" RPC balances: {rpc_active}/{len(rpc_sources)} available." if rpc_sources else ""
            await message.answer(f"Refresh finished. New transactions: {len(found)}. Sources: {active} active, {limited} rate limited, {unavailable} unavailable." + rpc_summary)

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
            await message.answer("Commands: /ping, /health, /balance, /income, /today, /month, /status, /refresh, /uncertain [PAGE], /recover KEY")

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
        try:
            await self.bot.set_my_commands([
                BotCommand(command="start", description="Show available commands"),
                BotCommand(command="ping", description="Check bot responsiveness"),
                BotCommand(command="health", description="Show service health"),
                BotCommand(command="balance", description="Show last known balances"),
                BotCommand(command="income", description="Show recent receipts"),
                BotCommand(command="today", description="Show today's receipts"),
                BotCommand(command="month", description="Show this month's receipts"),
                BotCommand(command="status", description="Show source status"),
                BotCommand(command="refresh", description="Run a read-only refresh"),
                BotCommand(command="uncertain", description="List uncertain notifications"),
                BotCommand(command="recover", description="Queue a notification recovery"),
            ])
        except TelegramNetworkError:
            logger.warning("Could not register Telegram command menu")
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
