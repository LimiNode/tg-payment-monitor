from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timezone
from decimal import InvalidOperation
from math import ceil
from time import monotonic
from zoneinfo import ZoneInfoNotFoundError

import httpx

from .config import DONATION_PROVIDERS, Settings
from .balance_rpc import BalanceRpc
from .donations import DonatePayProvider, DonationAlertsProvider
from .models import IncomingTransaction
from .providers import ProviderError, provider_for
from .storage import MonitorStore

logger = logging.getLogger(__name__)


class PollAlreadyRunning(RuntimeError):
    """Raised when a manual refresh overlaps an existing poll cycle."""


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
        self.balance_health: dict[str, dict[str, object]] = {}
        self.started_at = datetime.now(timezone.utc)
        self._started_monotonic = monotonic()
        self._poll_started_monotonic: float | None = None
        self._poll_finished_monotonic: float | None = None
        self.last_poll_started_at: datetime | None = None
        self.last_poll_finished_at: datetime | None = None
        self.last_poll_error: str | None = None
        self.last_poll_found = 0

    @property
    def poll_running(self) -> bool:
        return self._poll_lock.locked()

    @property
    def cycle_state(self) -> str:
        if self.poll_running:
            return "RUNNING"
        if self.last_poll_error:
            return "FAILED"
        if self.last_poll_finished_at is None:
            return "STARTING"
        return "IDLE"

    def limited_seconds(self, provider: str) -> int:
        return max(0, ceil(self._limited_until.get(provider, 0.0) - monotonic()))

    @property
    def uptime_seconds(self) -> int:
        return max(0, int(monotonic() - self._started_monotonic))

    @property
    def heartbeat_timeout_seconds(self) -> int:
        return max(60, self.settings.poll_interval_seconds * 2)

    @property
    def poll_timeout_seconds(self) -> float:
        # Allow six timed-out requests per enabled source in a full scan.
        sources = sum(wallet.enabled for wallet in self.settings.wallets)
        return max(self.heartbeat_timeout_seconds,
                   sources * 6 * self.settings.request_timeout_seconds)

    def heartbeat_status(self) -> str:
        """Return the lifecycle state used by the operator health check."""
        now = monotonic()
        if self.last_poll_error:
            return "UNHEALTHY"
        if self.poll_running:
            if self._poll_started_monotonic is None or now - self._poll_started_monotonic > self.poll_timeout_seconds:
                return "UNHEALTHY"
            return "STARTING" if self._poll_finished_monotonic is None else "HEALTHY"
        if self._poll_finished_monotonic is None:
            return "UNHEALTHY" if now - self._started_monotonic > self.poll_timeout_seconds else "STARTING"
        return "UNHEALTHY" if now - self._poll_finished_monotonic > self.heartbeat_timeout_seconds else "HEALTHY"

    async def poll_once(self, *, on_started: Callable[[], Awaitable[None]] | None = None) -> list[IncomingTransaction]:
        if self.poll_running:
            raise PollAlreadyRunning("A poll cycle is already running")
        async with self._poll_lock:
            try:
                self.last_poll_started_at = datetime.now(timezone.utc)
                self._poll_started_monotonic = monotonic()
                if on_started is not None:
                    await on_started()
                found = await self._poll()
                self.last_poll_error = None
                self.last_poll_found = len(found)
                return found
            except (Exception, asyncio.CancelledError) as exc:
                self.last_poll_error = type(exc).__name__
                raise
            finally:
                self.last_poll_finished_at = datetime.now(timezone.utc)
                self._poll_finished_monotonic = monotonic()

    async def _poll(self) -> list[IncomingTransaction]:
        own_client = self.client is None
        client = self.client or httpx.AsyncClient(timeout=self.settings.request_timeout_seconds)
        found: list[IncomingTransaction] = []
        try:
            for wallet in self.settings.wallets:
                if not wallet.enabled:
                    continue
                if self.settings.balance_rpc_url(wallet):
                    await self._poll_rpc_balance(wallet, client)
                if self._limited_until.get(wallet.provider, 0) > monotonic():
                    previous = self.provider_health.get(wallet.id, {})
                    self.provider_health[wallet.id] = {"status": "rate_limited", "last_success": previous.get("last_success"),
                                                       "baseline": previous.get("baseline"),
                                                       "rate_limit_seconds": self.limited_seconds(wallet.provider),
                                                       "error": "Provider cooldown is active"}
                    continue
                missing = self.settings.missing_provider_settings(wallet)
                if missing:
                    previous = self.provider_health.get(wallet.id, {})
                    self.provider_health[wallet.id] = {"status": "not_configured", "error": None,
                                                       "last_success": previous.get("last_success"),
                                                       "baseline": previous.get("baseline")}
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
                    if self.settings.balance_rpc_url(wallet):
                        snapshot = replace(snapshot, balance=None)
                    found.extend(self.store.record_poll(snapshot, transactions,
                                                       confirmations=wallet.confirmations_required, baseline=baseline,
                                                       historical_cutoff=legacy_cutoff))
                    if baseline:
                        logger.warning("Source %s: silent baseline established with %s operations; review history before enabling notifications", wallet.id, len(transactions))
                    self.provider_health[wallet.id] = {"status": "active", "last_success": snapshot.observed_at.isoformat(),
                                                       "baseline": baseline, "rate_limit_seconds": 0, "error": None}
                except (ProviderError, AttributeError, KeyError, TypeError, ValueError, InvalidOperation, OverflowError, ZoneInfoNotFoundError) as exc:
                    # Third-party errors and chained HTTP exceptions may include credential-bearing URLs.
                    error = str(exc) if isinstance(exc, ProviderError) else "Invalid provider response"
                    previous = self.provider_health.get(wallet.id, {})
                    status = exc.status if isinstance(exc, ProviderError) else "unavailable"
                    if status == "rate_limited":
                        delay = max(self.settings.poll_interval_seconds, exc.retry_after or 0)
                        self._limited_until[wallet.provider] = monotonic() + delay
                    self.provider_health[wallet.id] = {"status": status, "last_success": previous.get("last_success"),
                                                       "baseline": previous.get("baseline"),
                                                       "rate_limit_seconds": self.limited_seconds(wallet.provider),
                                                       "error": error}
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

    async def _poll_rpc_balance(self, wallet, client) -> None:
        key = "rpc:" + wallet.provider
        previous = self.balance_health.get(wallet.id, {})
        if self._limited_until.get(key, 0) > monotonic():
            self.balance_health[wallet.id] = {"status": "rate_limited", "last_success": previous.get("last_success"),
                                              "error": "RPC provider cooldown is active"}
            return
        try:
            snapshot = await BalanceRpc(client).read(wallet, self.settings.balance_rpc_url(wallet))
        except (ProviderError, KeyError, TypeError, ValueError, InvalidOperation) as exc:
            status = exc.status if isinstance(exc, ProviderError) else "unavailable"
            error = str(exc) if isinstance(exc, ProviderError) else "Invalid RPC balance response"
            if status == "rate_limited":
                self._limited_until[key] = monotonic() + max(self.settings.poll_interval_seconds, exc.retry_after or 0)
            self.balance_health[wallet.id] = {"status": status, "last_success": previous.get("last_success"), "error": error}
            if previous.get("error") != error:
                logger.warning("RPC balance %s: %s", wallet.id, error)
            return
        # A balance write must never create or advance a history checkpoint.
        self.store.update_balance(snapshot)
        self.balance_health[wallet.id] = {"status": "active", "last_success": snapshot.observed_at.isoformat(), "error": None}

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.poll_once()
            except PollAlreadyRunning:
                # A manual /refresh owns the lock. Do not let that expected
                # overlap terminate the supervision task and Telegram polling.
                logger.info("Scheduled poll skipped because another cycle is running")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.settings.poll_interval_seconds)
            except asyncio.TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()
