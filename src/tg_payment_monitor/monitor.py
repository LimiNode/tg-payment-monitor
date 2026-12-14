from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import httpx

from .config import Settings
from .models import IncomingTransaction
from .providers import ProviderError, provider_for
from .storage import MonitorStore

logger = logging.getLogger(__name__)


class PaymentMonitor:
    def __init__(self, settings: Settings, store: MonitorStore | None = None, *, client: httpx.AsyncClient | None = None, on_transaction: Callable[[IncomingTransaction], Awaitable[None]] | None = None):
        self.settings = settings
        self.store = store or MonitorStore(settings.database_path)
        self.client = client
        self.on_transaction = on_transaction
        self._stop = asyncio.Event()
        self.provider_health: dict[str, dict[str, object]] = {}

    async def poll_once(self) -> list[IncomingTransaction]:
        own_client = self.client is None
        client = self.client or httpx.AsyncClient(timeout=self.settings.request_timeout_seconds)
        found: list[IncomingTransaction] = []
        try:
            for wallet in self.settings.wallets:
                if not wallet.enabled:
                    continue
                try:
                    initial_baseline = self.settings.initial_sync_mode == "baseline" and self.store.checkpoint(wallet.id) is None
                    snapshot, transactions = await provider_for(self.settings, wallet, client).read(wallet)
                    self.store.update_balance(snapshot)
                    self.provider_health[wallet.id] = {"ok": True, "last_success": snapshot.observed_at.isoformat(), "error": None}
                    for tx in transactions:
                        if tx.is_test or tx.confirmations < wallet.confirmations_required:
                            continue
                        if self.store.record_transaction(tx):
                            if initial_baseline:
                                self.store.mark_notified(tx.key)
                            else:
                                found.append(tx)
                    self.store.set_checkpoint(wallet.id, wallet.provider, snapshot.observed_at.isoformat())
                except ProviderError as exc:
                    self.provider_health[wallet.id] = {"ok": False, "last_success": self.provider_health.get(wallet.id, {}).get("last_success"), "error": str(exc)}
                    logger.exception("Wallet provider failed: %s", wallet.id)
            for tx in self.store.unnotified_transactions():
                try:
                    self.store.mark_sending(tx.key)
                    if self.on_transaction:
                        await self.on_transaction(tx)
                    self.store.mark_notified(tx.key)
                except (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException):
                    self.store.mark_uncertain(tx.key)
                    logger.exception("Telegram notification outcome is uncertain for %s", tx.key)
                except Exception:
                    self.store.mark_pending(tx.key)
                    logger.exception("Telegram notification failed for %s", tx.key)
            return found
        finally:
            if own_client:
                await client.aclose()

    async def run(self) -> None:
        while not self._stop.is_set():
            await self.poll_once()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.settings.poll_interval_seconds)
            except asyncio.TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()
