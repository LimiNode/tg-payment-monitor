from __future__ import annotations

import sqlite3
import threading
from decimal import Decimal
from pathlib import Path

from .models import IncomingTransaction, WalletSnapshot


class MonitorStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as conn:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS transactions (
                tx_key TEXT PRIMARY KEY, wallet_id TEXT NOT NULL, provider TEXT NOT NULL,
                asset TEXT NOT NULL, tx_id TEXT NOT NULL, amount TEXT NOT NULL,
                confirmations INTEGER NOT NULL, observed_at TEXT NOT NULL, explorer_url TEXT NOT NULL,
                is_test INTEGER NOT NULL DEFAULT 0, notified_at TEXT
            );
            CREATE TABLE IF NOT EXISTS balances (
                wallet_id TEXT PRIMARY KEY, provider TEXT NOT NULL, asset TEXT NOT NULL,
                balance TEXT NOT NULL, observed_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_transactions_observed ON transactions(observed_at);
            """)

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def record_transaction(self, tx: IncomingTransaction) -> bool:
        with self._lock, self._connect() as conn:
            try:
                conn.execute("INSERT INTO transactions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)", (tx.key, tx.wallet_id, tx.provider, tx.asset, tx.tx_id, str(tx.amount), tx.confirmations, tx.observed_at.isoformat(), tx.explorer_url, int(tx.is_test)))
                return True
            except sqlite3.IntegrityError:
                return False

    def update_balance(self, snapshot: WalletSnapshot) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("INSERT INTO balances VALUES (?, ?, ?, ?, ?) ON CONFLICT(wallet_id) DO UPDATE SET provider=excluded.provider, asset=excluded.asset, balance=excluded.balance, observed_at=excluded.observed_at", (snapshot.wallet_id, snapshot.provider, snapshot.asset, str(snapshot.balance), snapshot.observed_at.isoformat()))

    def mark_notified(self, tx_key: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE transactions SET notified_at = datetime('now') WHERE tx_key = ?", (tx_key,))

    def unnotified_transactions(self, limit: int = 100) -> list[IncomingTransaction]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT wallet_id, provider, asset, tx_id, amount, confirmations, observed_at, explorer_url, is_test FROM transactions WHERE notified_at IS NULL ORDER BY observed_at LIMIT ?", (int(limit),)).fetchall()
        from datetime import datetime
        return [IncomingTransaction(row[0], row[1], row[2], row[3], Decimal(row[4]), int(row[5]), datetime.fromisoformat(row[6]), row[7], bool(row[8])) for row in rows]

    def balances(self) -> list[WalletSnapshot]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT wallet_id, provider, asset, balance, observed_at FROM balances ORDER BY wallet_id").fetchall()
        from datetime import datetime
        return [WalletSnapshot(row[0], row[1], row[2], Decimal(row[3]), datetime.fromisoformat(row[4])) for row in rows]

    def recent_transactions(self, limit: int = 20) -> list[IncomingTransaction]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT wallet_id, provider, asset, tx_id, amount, confirmations, observed_at, explorer_url, is_test FROM transactions ORDER BY observed_at DESC LIMIT ?", (int(limit),)).fetchall()
        from datetime import datetime
        return [IncomingTransaction(row[0], row[1], row[2], row[3], Decimal(row[4]), int(row[5]), datetime.fromisoformat(row[6]), row[7], bool(row[8])) for row in rows]

    def transactions_since(self, start_iso: str) -> list[IncomingTransaction]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT wallet_id, provider, asset, tx_id, amount, confirmations, observed_at, explorer_url, is_test FROM transactions WHERE observed_at >= ? ORDER BY observed_at DESC", (start_iso,)).fetchall()
        from datetime import datetime
        return [IncomingTransaction(row[0], row[1], row[2], row[3], Decimal(row[4]), int(row[5]), datetime.fromisoformat(row[6]), row[7], bool(row[8])) for row in rows]
