from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import InvalidOperation
from time import monotonic
from zoneinfo import ZoneInfoNotFoundError

import httpx

from .config import DONATION_PROVIDERS, Settings
from .donations import DonatePayProvider, DonationAlertsProvider
from .models import IncomingTransaction
from .providers import ProviderError, provider_for
from .storage import MonitorStore

logger = logging.getLogger(__name__)


def source_for(settings, wallet, client):
    if wallet.provider == "donatepay":
        return DonatePayProvider(client, settings)
    if wallet.provider == "donationalerts":
        return DonationAlertsProvider(client, settings)
    return provider_for(settings, wallet, client)


class PaymentMonitor:
    def __init__(self, settings: Settings, store: MonitorStore | None = None, *, client: httpx.AsyncClient | None = None, on_transaction: Callable[[IncomingTransaction], Awaitable[None]] | None = None):
        self.settings = settings
        self.store = store or MonitorStore(settings.database_path)
        self.client = client
        self.on_transaction = on_transaction
        self._stop = asyncio.Event()
        self._poll_lock = asyncio.Lock()
        self._limited_until: dict[str, float] = {}
        self.provider_health: dict[str, dict[str, object]] = {}

    async def poll_once(self) -> list[IncomingTransaction]:
        async with self._poll_lock:
            return await self._poll()

    async def _poll(self) -> list[IncomingTransaction]:
        own_client = self.client is None
        client = self.client or httpx.AsyncClient(timeout=self.settings.request_timeout_seconds)
        found: list[IncomingTransaction] = []
        try:
            for wallet in self.settings.wallets:
                if not wallet.enabled:
                    continue
                if self._limited_until.get(wallet.provider, 0) > monotonic():
                    previous = self.provider_health.get(wallet.id, {})
                    self.provider_health[wallet.id] = {"status": "rate_limited", "last_success": previous.get("last_success"),
                                                       "error": "Provider cooldown is active"}
                    continue
                missing = self.settings.missing_provider_settings(wallet)
                if missing:
                    self.provider_health[wallet.id] = {"status": "not_configured", "error": None, "last_success": None}
                    continue
                try:
                    checkpoint = self.store.checkpoint(wallet.id)
                    baseline = checkpoint is None and self.settings.initial_sync_mode != "backfill"
                    legacy_cutoff = (
                        datetime.fromisoformat(checkpoint)
                        if checkpoint and wallet.provider not in DONATION_PROVIDERS
                        and not checkpoint.startswith(("block:", "time-ms:"))
                        and self.settings.initial_sync_mode != "backfill" else None
                    )
                    provider = source_for(self.settings, wallet, client)
                    snapshot, transactions = await provider.read(wallet, checkpoint=checkpoint)
                    found.extend(self.store.record_poll(snapshot, transactions,
                                                       confirmations=wallet.confirmations_required, baseline=baseline,
                                                       historical_cutoff=legacy_cutoff))
                    self.provider_health[wallet.id] = {"status": "active", "last_success": snapshot.observed_at.isoformat(), "error": None}
                except (ProviderError, AttributeError, KeyError, TypeError, ValueError, InvalidOperation, OverflowError, ZoneInfoNotFoundError) as exc:
                    # Third-party errors and chained HTTP exceptions may include credential-bearing URLs.
                    error = str(exc) if isinstance(exc, ProviderError) else "Invalid provider response"
                    previous = self.provider_health.get(wallet.id, {})
                    status = exc.status if isinstance(exc, ProviderError) else "unavailable"
                    if status == "rate_limited":
                        delay = max(self.settings.poll_interval_seconds, exc.retry_after or 0)
                        self._limited_until[wallet.provider] = monotonic() + delay
                    self.provider_health[wallet.id] = {"status": status, "last_success": previous.get("last_success"), "error": error}
                    if previous.get("error") != error:
                        logger.warning("Source %s: %s", wallet.id, error)
            if self.on_transaction is None:
                return found
            for tx in self.store.unnotified_transactions():
                try:
                    self.store.mark_sending(tx.key)
                    await self.on_transaction(tx)
                    self.store.mark_notified(tx.key)
                except (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException):
                    self.store.mark_uncertain(tx.key)
                    logger.warning("Telegram notification delivery is uncertain")
                except Exception:
                    self.store.mark_pending(tx.key)
                    logger.warning("Telegram notification delivery failed")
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
