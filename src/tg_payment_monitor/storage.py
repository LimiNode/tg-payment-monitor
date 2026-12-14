from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from .models import IncomingTransaction, WalletSnapshot


class InstanceLock:
    """Small cross-platform lock preventing two monitors using one SQLite file."""

    def __init__(self, database_path: str | Path):
        self.path = Path(database_path).with_suffix(Path(database_path).suffix + ".lock")
        self._owned = False

    def acquire(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("x", encoding="ascii") as handle:
                handle.write(str(__import__("os").getpid()))
            self._owned = True
        except FileExistsError as exc:
            raise RuntimeError(f"Another monitor instance is using {self.path}") from exc

    def release(self) -> None:
        if self._owned:
            self.path.unlink(missing_ok=True)
            self._owned = False

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_):
        self.release()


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
                is_test INTEGER NOT NULL DEFAULT 0, notified_at TEXT,
                occurred_at TEXT, first_seen_at TEXT,
                notification_state TEXT NOT NULL DEFAULT 'pending',
                notification_attempts INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS balances (
                wallet_id TEXT PRIMARY KEY, provider TEXT NOT NULL, asset TEXT NOT NULL,
                balance TEXT NOT NULL, observed_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_transactions_observed ON transactions(observed_at);
            CREATE TABLE IF NOT EXISTS sync_checkpoints (
                wallet_id TEXT PRIMARY KEY, provider TEXT NOT NULL, checkpoint TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(transactions)")}
            for name, definition in (
                ("occurred_at", "TEXT"), ("first_seen_at", "TEXT"),
                ("notification_state", "TEXT NOT NULL DEFAULT 'pending'"),
                ("notification_attempts", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in columns:
                    conn.execute(f"ALTER TABLE transactions ADD COLUMN {name} {definition}")
            conn.execute("UPDATE transactions SET occurred_at=COALESCE(occurred_at, observed_at), first_seen_at=COALESCE(first_seen_at, observed_at)")
            conn.execute("UPDATE transactions SET notification_state=CASE WHEN notified_at IS NOT NULL THEN 'sent' ELSE 'pending' END WHERE notification_state IS NULL OR notification_state=''")
            # A process can stop after Telegram accepted a request but before
            # SQLite records the outcome. Never replay that ambiguous attempt.
            conn.execute("UPDATE transactions SET notification_state='uncertain' WHERE notification_state='sending' AND notified_at IS NULL")

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def record_transaction(self, tx: IncomingTransaction) -> bool:
        with self._lock, self._connect() as conn:
            try:
                occurred = tx.occurred_at.isoformat()
                first_seen = (tx.first_seen_at or datetime.now(timezone.utc)).isoformat()
                conn.execute("INSERT INTO transactions (tx_key,wallet_id,provider,asset,tx_id,amount,confirmations,observed_at,explorer_url,is_test,notified_at,occurred_at,first_seen_at,notification_state,notification_attempts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, 'pending', 0)", (tx.key, tx.wallet_id, tx.provider, tx.asset, tx.tx_id, str(tx.amount), tx.confirmations, first_seen, tx.explorer_url, int(tx.is_test), occurred, first_seen))
                return True
            except sqlite3.IntegrityError:
                conn.execute("UPDATE transactions SET confirmations = MAX(confirmations, ?), occurred_at = COALESCE(occurred_at, ?) WHERE tx_key = ?", (tx.confirmations, tx.occurred_at.isoformat(), tx.key))
                return False

    def update_balance(self, snapshot: WalletSnapshot) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("INSERT INTO balances VALUES (?, ?, ?, ?, ?) ON CONFLICT(wallet_id) DO UPDATE SET provider=excluded.provider, asset=excluded.asset, balance=excluded.balance, observed_at=excluded.observed_at", (snapshot.wallet_id, snapshot.provider, snapshot.asset, str(snapshot.balance), snapshot.observed_at.isoformat()))

    def mark_notified(self, tx_key: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE transactions SET notified_at = datetime('now'), notification_state='sent' WHERE tx_key = ?", (tx_key,))

    def mark_sending(self, tx_key: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE transactions SET notification_state='sending', notification_attempts=notification_attempts+1 WHERE tx_key = ?", (tx_key,))

    def mark_uncertain(self, tx_key: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE transactions SET notification_state='uncertain' WHERE tx_key = ?", (tx_key,))

    def recover_uncertain(self, tx_key: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE transactions SET notification_state='pending' WHERE tx_key = ? AND notification_state='uncertain'", (tx_key,))

    def mark_pending(self, tx_key: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE transactions SET notification_state='pending' WHERE tx_key = ?", (tx_key,))

    def set_checkpoint(self, wallet_id: str, provider: str, checkpoint: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("INSERT INTO sync_checkpoints(wallet_id,provider,checkpoint,updated_at) VALUES(?,?,?,datetime('now')) ON CONFLICT(wallet_id) DO UPDATE SET provider=excluded.provider,checkpoint=excluded.checkpoint,updated_at=excluded.updated_at", (wallet_id, provider, checkpoint))

    def checkpoint(self, wallet_id: str) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT checkpoint FROM sync_checkpoints WHERE wallet_id=?", (wallet_id,)).fetchone()
        return row[0] if row else None

    def uncertain_notifications(self) -> int:
        with self._lock, self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM transactions WHERE notification_state='uncertain'").fetchone()[0])

    def unnotified_transactions(self, limit: int = 100) -> list[IncomingTransaction]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT wallet_id, provider, asset, tx_id, amount, confirmations, occurred_at, first_seen_at, explorer_url, is_test, tx_key FROM transactions WHERE notification_state='pending' AND notified_at IS NULL ORDER BY first_seen_at LIMIT ?", (int(limit),)).fetchall()
        return [IncomingTransaction(row[0], row[1], row[2], row[3], Decimal(row[4]), int(row[5]), datetime.fromisoformat(row[6]), datetime.fromisoformat(row[7]) if row[7] else None, row[8], bool(row[9]), row[10].rsplit(":", 1)[-1] if row[10].count(":") > 3 else "") for row in rows]

    def balances(self) -> list[WalletSnapshot]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT wallet_id, provider, asset, balance, observed_at FROM balances ORDER BY wallet_id").fetchall()
        return [WalletSnapshot(row[0], row[1], row[2], Decimal(row[3]), datetime.fromisoformat(row[4])) for row in rows]

    def recent_transactions(self, limit: int = 20) -> list[IncomingTransaction]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT wallet_id, provider, asset, tx_id, amount, confirmations, occurred_at, first_seen_at, explorer_url, is_test, tx_key FROM transactions ORDER BY occurred_at DESC LIMIT ?", (int(limit),)).fetchall()
        return [IncomingTransaction(row[0], row[1], row[2], row[3], Decimal(row[4]), int(row[5]), datetime.fromisoformat(row[6]), datetime.fromisoformat(row[7]) if row[7] else None, row[8], bool(row[9]), row[10].rsplit(":", 1)[-1] if row[10].count(":") > 3 else "") for row in rows]

    def transactions_since(self, start_iso: str) -> list[IncomingTransaction]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT wallet_id, provider, asset, tx_id, amount, confirmations, occurred_at, first_seen_at, explorer_url, is_test, tx_key FROM transactions WHERE occurred_at >= ? ORDER BY occurred_at DESC", (start_iso,)).fetchall()
        return [IncomingTransaction(row[0], row[1], row[2], row[3], Decimal(row[4]), int(row[5]), datetime.fromisoformat(row[6]), datetime.fromisoformat(row[7]) if row[7] else None, row[8], bool(row[9]), row[10].rsplit(":", 1)[-1] if row[10].count(":") > 3 else "") for row in rows]
