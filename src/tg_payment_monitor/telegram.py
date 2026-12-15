from __future__ import annotations

import asyncio
import html
import logging
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from time import monotonic

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramNetworkError
from aiogram.filters import Command
from aiogram.types import (BotCommand, BotCommandScopeChat, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

from .config import Settings
from .localization import Locales, Text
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


class TelegramMonitor:
    def __init__(self, settings: Settings):
        if settings.telegram_admin_chat_id <= 0 or settings.telegram_admin_chat_id not in settings.telegram_admin_user_ids:
            raise ValueError("Configure the owner's private Telegram chat and include its ID in the admin allowlist")
        self.settings = settings
        self.bot = Bot(settings.telegram_bot_token)
        self.dispatcher = Dispatcher()
        self.router = Router()
        self.lock = InstanceLock(settings.database_path)
        self.locales = Locales()
        self._language_code = "en"
        self._register_handlers()

    def _load_language(self) -> None:
        try:
            self._language_code = self.locales.normalize(self.monitor.store.language()) or "en"
        except (AttributeError, OSError, sqlite3.Error):
            self._language_code = "en"
            logger.warning("Could not load language preference; using English")

    def _language(self) -> str:
        return self._language_code

    def _text(self) -> Text:
        return self.locales.for_language(self._language())

    def _keyboard(self) -> InlineKeyboardMarkup:
        selected = self._language()
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=catalog["name"] + (" ✓" if code == selected else ""),
                                 callback_data="language:" + code)
        ] for code, catalog in sorted(self.locales.catalogs.items())])

    async def _set_menu(self, text: Text) -> None:
        try:
            await self.bot.set_my_commands([
                BotCommand(command=command, description=description)
                for command, description in text.catalog["menu"].items()
            ], scope=BotCommandScopeChat(chat_id=self.settings.telegram_admin_chat_id))
        except Exception:
            logger.warning("Could not register Telegram command menu")

    def _authorized(self, message: Message) -> bool:
        return bool(
            message.chat.type == "private"
            and message.chat.id == self.settings.telegram_admin_chat_id
            and message.from_user
            and message.from_user.id in self.settings.telegram_admin_user_ids
            and message.from_user.id == message.chat.id
        )

    def _authorized_callback(self, query: CallbackQuery) -> bool:
        message = query.message
        return bool(
            isinstance(message, Message)
            and message.chat.type == "private"
            and message.chat.id == self.settings.telegram_admin_chat_id
            and query.from_user.id == message.chat.id
            and query.from_user.id in self.settings.telegram_admin_user_ids
        )

    def _counts(self) -> dict[str, int]:
        enabled = [wallet for wallet in self.settings.wallets if wallet.enabled]
        health = self.monitor.provider_health
        rpc = [wallet for wallet in enabled if self.settings.balance_rpc_url(wallet)]
        return dict(
            total=len(enabled),
            active=sum(health.get(w.id, {}).get("status") == "active" for w in enabled),
            limited=sum(health.get(w.id, {}).get("status") == "rate_limited" for w in enabled),
            unavailable=sum(health.get(w.id, {}).get("status") not in {"active", "rate_limited"} for w in enabled),
            rpc_total=len(rpc),
            rpc_active=sum(self.monitor.balance_health.get(w.id, {}).get("status") == "active" for w in rpc),
        )

    async def _save_language(self, code: str) -> str:
        text = self._text()
        try:
            self.monitor.store.set_language(code)
        except (OSError, sqlite3.Error):
            return text("language_error")
        self._language_code = code
        text = self.locales.for_language(code)
        await self._set_menu(text)
        return text("language_saved", language=text("name"))

    def _register_handlers(self) -> None:
        @self.router.message(Command("balance"))
        async def balance(message: Message):
            if not self._authorized(message): return
            text = self._text()
            latest = {item.wallet_id: item for item in self.monitor.store.balances()}
            lines = [text("balance_title")]
            for source in self.settings.wallets:
                item = latest.get(source.id)
                if item and item.balance is not None:
                    stale = (datetime.now(timezone.utc) - item.observed_at).total_seconds() > self.settings.poll_interval_seconds * 2
                    value = _money(item.balance, item.asset) + text("observed", stale=text("stale") if stale else "", age=text.age(item.observed_at))
                elif not source.enabled:
                    value = text.state("disabled")
                elif source.provider == "donationalerts":
                    value = text("balance_unsupported")
                else:
                    value = text.state("unavailable")
                if source.enabled and self.settings.balance_rpc_url(source):
                    rpc = self.monitor.balance_health.get(source.id, {})
                    value += "; " + text("rpc", status=text.state(rpc.get("status") or "awaiting"))
                lines.append(f"{html.escape(source.id)}: {value}")
            await message.answer("\n".join(lines), parse_mode="HTML")

        @self.router.message(Command("income"))
        async def income(message: Message):
            if not self._authorized(message): return
            text = self._text()
            lines = [text("item", wallet=html.escape(item.wallet_id), money=_money(item.amount, item.asset),
                          when=_when(item), status=text.state(item.status), id=html.escape(item.tx_id[:16]))
                     for item in self.monitor.store.recent_transactions(20)]
            await message.answer(text("income_title") + "\n" + ("\n".join(lines) or text("no_operations")), parse_mode="HTML")

        @self.router.message(Command("today"))
        async def today(message: Message):
            if not self._authorized(message): return
            text = self._text()
            start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
            await message.answer(text("today_title") + "\n" + (_total_lines(self.monitor.store.transactions_since(start)) or text("today_empty")), parse_mode="HTML")

        @self.router.message(Command("month"))
        async def month(message: Message):
            if not self._authorized(message): return
            text = self._text()
            start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
            await message.answer(text("month_title") + "\n" + (_total_lines(self.monitor.store.transactions_since(start)) or text("month_empty")), parse_mode="HTML")

        @self.router.message(Command("status"))
        async def status(message: Message):
            if not self._authorized(message): return
            text = self._text()
            lines = [f"<b>{html.escape(self.settings.bot_name)}</b>", text("status_summary",
                cycle=text.state(self.monitor.cycle_state), interval=text.duration(self.settings.poll_interval_seconds),
                last=text.age(self.monitor.last_poll_finished_at), found=self.monitor.last_poll_found,
                pending=self.monitor.store.pending_notifications(), uncertain=self.monitor.store.uncertain_notifications())]
            for wallet in self.settings.wallets:
                item = self.monitor.provider_health.get(wallet.id, {})
                if wallet.enabled and self.settings.balance_rpc_url(wallet):
                    rpc = self.monitor.balance_health.get(wallet.id, {})
                    lines.append(text("source_rpc", wallet=html.escape(wallet.id), status=text.state(rpc.get("status") or "awaiting"), last=html.escape(str(rpc.get("last_success") or text("never")))))
                status = ("disabled" if not wallet.enabled else "not_configured" if self.settings.missing_provider_settings(wallet) else item.get("status") or "awaiting")
                last = html.escape(str(item.get("last_success") or text("never")))
                if status == "active":
                    line = text("source_ok", wallet=html.escape(wallet.id), mode=text.state("baseline" if item.get("baseline") else "live"), last=last)
                else:
                    line = text("source", wallet=html.escape(wallet.id), status=text.state(status), last=last)
                    if item.get("rate_limit_seconds"):
                        line += text("cooldown", duration=text.duration(item["rate_limit_seconds"]))
                    if item.get("error"):
                        line += text("source_error", error=text.catalog["errors"].get(status, text.catalog["errors"]["unavailable"]))
                lines.append(line)
            await message.answer("\n".join(lines), parse_mode="HTML")

        @self.router.message(Command("ping"))
        async def ping(message: Message):
            if not self._authorized(message): return
            await message.answer(self._text()("ping"))

        @self.router.message(Command("health"))
        async def health(message: Message):
            if not self._authorized(message): return
            text = self._text()
            try:
                database = self.monitor.store.healthcheck()
                pending = self.monitor.store.pending_notifications()
                uncertain = self.monitor.store.uncertain_notifications()
            except Exception:
                database, pending, uncertain = False, None, None
            counts = self._counts()
            heartbeat = self.monitor.heartbeat_status()
            if not database or heartbeat == "UNHEALTHY":
                overall = "UNHEALTHY"
            elif heartbeat == "STARTING":
                overall = "STARTING"
            elif counts["unavailable"] == counts["total"] and counts["total"]:
                overall = "UNHEALTHY"
            elif counts["active"] != counts["total"] or counts["rpc_active"] != counts["rpc_total"] or not counts["total"] or pending or uncertain:
                overall = "DEGRADED"
            else:
                overall = "HEALTHY"
            await message.answer(text("health", name=html.escape(self.settings.bot_name), overall=text.state(overall),
                uptime=text.duration(self.monitor.uptime_seconds), database=text.state("OK" if database else "FAILED"),
                cycle=text.state(self.monitor.cycle_state), heartbeat=text.state(heartbeat),
                started=text.age(self.monitor.last_poll_started_at), finished=text.age(self.monitor.last_poll_finished_at),
                error=html.escape(self.monitor.last_poll_error or text("none")), interval=text.duration(self.settings.poll_interval_seconds),
                pending=pending if pending is not None else text("na"), uncertain=uncertain if uncertain is not None else text("na"), **counts), parse_mode="HTML")

        @self.router.message(Command("refresh"))
        async def refresh(message: Message):
            if not self._authorized(message): return
            text = self._text()
            if self.monitor.poll_running:
                await message.answer(text("refresh_busy"))
                return
            progress = None
            started = monotonic()

            async def acknowledge():
                nonlocal progress
                # The poll lock is already held, including while Telegram is awaited.
                try:
                    async with asyncio.timeout(10):
                        progress = await message.answer(text("refresh_progress"))
                except Exception:
                    logger.warning("Could not send refresh progress")

            try:
                found = await self.monitor.poll_once(on_started=acknowledge)
            except PollAlreadyRunning:
                await message.answer(text("refresh_busy"))
                return
            except Exception:
                logger.warning("Manual refresh failed")
                result = text("refresh_failed_result", error=text("refresh_error"), elapsed=text.duration(monotonic() - started))
            else:
                counts = self._counts()
                complete = counts["active"] == counts["total"] and counts["rpc_active"] == counts["rpc_total"] and counts["total"] > 0
                title = text("refresh_ok" if complete else "refresh_partial" if counts["active"] or counts["rpc_active"] else "refresh_error")
                result = text("refresh_result", title=title, found=len(found), elapsed=text.duration(monotonic() - started), **counts)
            if progress is not None:
                try:
                    async with asyncio.timeout(10):
                        await progress.edit_text(result)
                    return
                except Exception:
                    logger.warning("Could not edit refresh result; attempting one final message")
            try:
                async with asyncio.timeout(10):
                    await message.answer(result)
            except Exception:
                logger.warning("Could not send refresh result")

        @self.router.message(Command("recover"))
        async def recover(message: Message):
            if not self._authorized(message): return
            text = self._text()
            parts = (message.text or "").split(maxsplit=1)
            if len(parts) != 2:
                await message.answer(text("recover_usage"))
                return
            recovered = self.monitor.store.recover_uncertain(parts[1].strip())
            await message.answer(text("recover_ok" if recovered else "recover_missing"))

        @self.router.message(Command("uncertain"))
        async def uncertain(message: Message):
            if not self._authorized(message): return
            text = self._text()
            parts = (message.text or "").split()
            try:
                page = int(parts[1]) if len(parts) == 2 else 1
                if len(parts) > 2 or not 1 <= page <= 1_000_000:
                    raise ValueError
            except ValueError:
                await message.answer(text("uncertain_usage"))
                return
            items = self.monitor.store.uncertain_transactions(limit=5, offset=(page - 1) * 5)
            if not items:
                await message.answer(text("uncertain_empty"))
                return
            await message.answer(text("uncertain_header", page=page, next=page + 1))
            for item in items:
                await message.answer(text("uncertain_item", wallet=html.escape(item.wallet_id), money=_money(item.amount, item.asset),
                    when=_when(item), status=text.state(item.status), key=html.escape(item.key)), parse_mode="HTML")

        @self.router.message(Command("start", "help"))
        async def help_message(message: Message):
            if not self._authorized(message): return
            text = self._text()
            await message.answer(text("help", name=html.escape(self.settings.bot_name), language=text("name")), parse_mode="HTML", reply_markup=self._keyboard())

        @self.router.message(Command("language"))
        async def language(message: Message):
            if not self._authorized(message): return
            parts = (message.text or "").split()
            text = self._text()
            if len(parts) == 1:
                result = text("language_prompt", language=text("name"))
            else:
                code = self.locales.normalize(parts[1]) if len(parts) == 2 else None
                result = await self._save_language(code) if code else text("language_invalid")
            await message.answer(result, reply_markup=self._keyboard())

        @self.router.callback_query(F.data.startswith("language:"))
        async def language_callback(query: CallbackQuery):
            if not self._authorized_callback(query): return
            code = self.locales.normalize((query.data or "").removeprefix("language:"))
            if not code:
                await query.answer(self._text()("language_invalid"))
                return
            result = await self._save_language(code)
            await query.answer(result)
            await query.message.edit_text(result, reply_markup=self._keyboard())

        self.dispatcher.include_router(self.router)

    async def notify_transaction(self, tx: IncomingTransaction) -> None:
        text = self._text()
        category = text("new_donation" if tx.provider in {"donatepay", "donationalerts"} else "new_transfer")
        result = text("notification", category=category, money=_money(tx.amount, tx.asset), wallet=html.escape(tx.wallet_id),
            provider=html.escape(tx.provider), when=_when(tx), status=text.state(tx.status), id=html.escape(tx.tx_id))
        if tx.net is not None:
            result += text("net", money=_money(tx.net, tx.asset))
        if tx.fee is not None:
            result += text("fee", money=_money(tx.fee, tx.asset))
        if tx.explorer_url:
            result += f'\n<a href="{html.escape(tx.explorer_url, quote=True)}">{text("explorer")}</a>'
        try:
            await self.bot.send_message(self.settings.telegram_admin_chat_id, result, parse_mode="HTML", disable_web_page_preview=True)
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
        self._load_language()
        await self._set_menu(self._text())
        monitor_task = asyncio.create_task(self.monitor.run(), name="payment-monitor")
        polling_task = asyncio.create_task(self.dispatcher.start_polling(self.bot, allowed_updates=["message", "callback_query"]), name="telegram-polling")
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
