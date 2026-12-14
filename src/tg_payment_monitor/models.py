from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class IncomingTransaction:
    wallet_id: str
    provider: str
    asset: str
    tx_id: str
    amount: Decimal
    confirmations: int
    occurred_at: datetime
    first_seen_at: datetime | None = None
    explorer_url: str = ""
    is_test: bool = False
    event_id: str = ""
    status: str = "confirmed"
    net: Decimal | None = None
    fee: Decimal | None = None

    @property
    def observed_at(self) -> datetime:
        """Backward-compatible alias for the first-observed timestamp."""
        return self.first_seen_at or self.occurred_at

    @property
    def key(self) -> str:
        suffix = f":{self.event_id}" if self.event_id else ""
        return f"{self.provider}:{self.asset}:{self.wallet_id}:{self.tx_id}{suffix}"


@dataclass(frozen=True, slots=True)
class WalletSnapshot:
    wallet_id: str
    provider: str
    asset: str
    balance: Decimal | None
    observed_at: datetime
    cursor: str | None = None


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
