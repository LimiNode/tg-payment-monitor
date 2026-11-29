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
    observed_at: datetime
    explorer_url: str = ""
    is_test: bool = False

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.asset}:{self.wallet_id}:{self.tx_id}"


@dataclass(frozen=True, slots=True)
class WalletSnapshot:
    wallet_id: str
    provider: str
    asset: str
    balance: Decimal
    observed_at: datetime


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
