from __future__ import annotations

import os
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
        self._handle = None

    def acquire(self) -> None:
        if self._handle is not None:
            raise RuntimeError("The monitor lock is already held")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise RuntimeError(f"Another monitor instance is using {self.path}") from None
        self._handle = handle

    def release(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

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
            CREATE TABLE IF NOT EXISTS preferences (
                name TEXT PRIMARY KEY, value TEXT NOT NULL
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
                ("notification_attempts", "INTEGER NOT NULL DEFAULT 0"), ("event_id", "TEXT"),
                ("status", "TEXT NOT NULL DEFAULT 'confirmed'"), ("net", "TEXT"), ("fee", "TEXT"),
            ):
                if name not in columns:
                    conn.execute(f"ALTER TABLE transactions ADD COLUMN {name} {definition}")
            conn.execute("UPDATE transactions SET occurred_at=COALESCE(occurred_at, observed_at), first_seen_at=COALESCE(first_seen_at, observed_at)")
            conn.execute("UPDATE transactions SET notification_state=CASE WHEN notified_at IS NOT NULL THEN 'sent' ELSE 'pending' END WHERE notification_state IS NULL OR notification_state=''")
            # A process can stop after Telegram accepted a request but before
            # SQLite records the outcome. Never replay that ambiguous attempt.
            conn.execute("UPDATE transactions SET notification_state='uncertain' WHERE notification_state='sending' AND notified_at IS NULL")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_transactions_occurred ON transactions(occurred_at)")

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def language(self) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM preferences WHERE name='language'").fetchone()
        return row[0] if row else None

    def set_language(self, language: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("INSERT INTO preferences(name,value) VALUES('language',?) "
                         "ON CONFLICT(name) DO UPDATE SET value=excluded.value", (language,))

    def record_transaction(self, tx: IncomingTransaction) -> bool:
        with self._lock, self._connect() as conn:
            return self._record(conn, tx, "pending")

    @staticmethod
    def _record(conn, tx: IncomingTransaction, state: str) -> bool:
        occurred = tx.occurred_at.astimezone(timezone.utc).isoformat()
        seen = (tx.first_seen_at or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
        result = conn.execute("""
            INSERT INTO transactions (
                tx_key, wallet_id, provider, asset, tx_id, amount, confirmations,
                observed_at, explorer_url, is_test, occurred_at, first_seen_at, notification_state,
                event_id, status, net, fee
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tx_key) DO NOTHING
        """, (tx.key, tx.wallet_id, tx.provider, tx.asset, tx.tx_id, str(tx.amount), tx.confirmations,
              seen, tx.explorer_url, int(tx.is_test), occurred, seen, state, tx.event_id, tx.status,
              str(tx.net) if tx.net is not None else None, str(tx.fee) if tx.fee is not None else None))
        if result.rowcount:
            return True
        if tx.status in {"refunded", "cancelled"}:
            conn.execute("""UPDATE transactions SET status=?, notification_state=CASE
                WHEN notification_state IN ('pending', 'waiting', 'waiting_baseline') THEN 'suppressed'
                ELSE notification_state END WHERE tx_key=?""", (tx.status, tx.key))
            return False
        row = conn.execute("SELECT status, notification_state FROM transactions WHERE tx_key=?", (tx.key,)).fetchone()
        conn.execute("""UPDATE transactions SET confirmations=?, notification_state=CASE
            WHEN notification_state='waiting' AND status='confirmed' THEN ? ELSE notification_state END
            WHERE tx_key=?""", (tx.confirmations, state, tx.key))
        if row["notification_state"] == "waiting_baseline" and state in {"pending", "suppressed"}:
            conn.execute("UPDATE transactions SET notification_state='suppressed' WHERE tx_key=?", (tx.key,))
        return row["status"] == "confirmed" and row["notification_state"] == "waiting" and state == "pending"

    def record_poll(self, snapshot: WalletSnapshot, transactions: list[IncomingTransaction], *,
                    confirmations: int, baseline: bool, historical_cutoff: datetime | None = None) -> list[IncomingTransaction]:
        found = []
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if snapshot.balance is not None:
                self._balance(conn, snapshot)
            for tx in transactions:
                if tx.is_test:
                    continue
                silent = baseline or (historical_cutoff is not None and tx.occurred_at <= historical_cutoff)
                # Match at most one legacy TRC-20 row to its first re-observed,
                # same-amount event. Further log indices keep their own keys.
                if tx.provider == "tron" and tx.event_id and tx.asset.upper() not in {"TRX", "NATIVE"}:
                    legacy_key = tx.key.removesuffix(f":{tx.event_id}")
                    legacy = conn.execute("SELECT amount FROM transactions WHERE tx_key=?", (legacy_key,)).fetchone()
                    if legacy and Decimal(legacy["amount"]) == tx.amount:
                        conn.execute("""UPDATE transactions SET tx_key=?, event_id=? WHERE tx_key=?
                            AND NOT EXISTS (SELECT 1 FROM transactions WHERE tx_key=?)""",
                                     (tx.key, tx.event_id, legacy_key, tx.key))
                if tx.status != "confirmed":
                    state = "suppressed"
                elif tx.confirmations < confirmations:
                    state = "waiting_baseline" if silent else "waiting"
                else:
                    state = "suppressed" if silent else "pending"
                if self._record(conn, tx, state) and state == "pending":
                    found.append(tx)
            self._checkpoint(conn, snapshot.wallet_id, snapshot.provider,
                             snapshot.cursor or snapshot.observed_at.isoformat())
        return found

    def update_balance(self, snapshot: WalletSnapshot) -> None:
        with self._lock, self._connect() as conn:
            if snapshot.balance is not None:
                self._balance(conn, snapshot)

    @staticmethod
    def _balance(conn, snapshot):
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

    def recover_uncertain(self, tx_key: str) -> bool:
        with self._lock, self._connect() as conn:
            result = conn.execute("""UPDATE transactions SET notification_state='pending'
                WHERE tx_key=? AND notification_state='uncertain'
                AND notified_at IS NULL AND status='confirmed' AND is_test=0""", (tx_key,))
            return result.rowcount == 1

    def mark_pending(self, tx_key: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE transactions SET notification_state='pending' WHERE tx_key = ?", (tx_key,))

    def set_checkpoint(self, wallet_id: str, provider: str, checkpoint: str) -> None:
        with self._lock, self._connect() as conn:
            self._checkpoint(conn, wallet_id, provider, checkpoint)

    @staticmethod
    def _checkpoint(conn, wallet_id, provider, checkpoint):
        conn.execute("INSERT INTO sync_checkpoints(wallet_id,provider,checkpoint,updated_at) VALUES(?,?,?,datetime('now')) ON CONFLICT(wallet_id) DO UPDATE SET provider=excluded.provider,checkpoint=excluded.checkpoint,updated_at=excluded.updated_at", (wallet_id, provider, checkpoint))

    def checkpoint(self, wallet_id: str) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT checkpoint FROM sync_checkpoints WHERE wallet_id=?", (wallet_id,)).fetchone()
        return row[0] if row else None

    def uncertain_notifications(self) -> int:
        with self._lock, self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM transactions WHERE notification_state='uncertain'").fetchone()[0])

    def pending_notifications(self) -> int:
        with self._lock, self._connect() as conn:
            return int(conn.execute("""SELECT COUNT(*) FROM transactions
                WHERE notification_state='pending' AND notified_at IS NULL
                AND status='confirmed' AND is_test=0""").fetchone()[0])

    def healthcheck(self) -> bool:
        """Verify that the local SQLite store can be opened and queried."""
        with self._lock, self._connect() as conn:
            conn.execute("SELECT 1").fetchone()
        return True

    def uncertain_transactions(self, *, limit: int = 5, offset: int = 0) -> list[IncomingTransaction]:
        return self._transactions("""WHERE notification_state='uncertain'
            ORDER BY first_seen_at, tx_key LIMIT ? OFFSET ?""", (limit, offset))

    def unnotified_transactions(self, limit: int = 100) -> list[IncomingTransaction]:
        return self._transactions("""WHERE notification_state='pending' AND notified_at IS NULL
            AND status='confirmed' AND is_test=0 ORDER BY first_seen_at LIMIT ?""", (limit,))

    def balances(self) -> list[WalletSnapshot]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT wallet_id, provider, asset, balance, observed_at FROM balances ORDER BY wallet_id").fetchall()
        return [WalletSnapshot(row[0], row[1], row[2], Decimal(row[3]), datetime.fromisoformat(row[4])) for row in rows]

    def recent_transactions(self, limit: int = 20) -> list[IncomingTransaction]:
        return self._transactions("WHERE is_test=0 ORDER BY occurred_at DESC LIMIT ?", (limit,))

    def transactions_since(self, start_iso: str) -> list[IncomingTransaction]:
        return self._transactions("""WHERE occurred_at >= ? AND status='confirmed'
            AND notification_state NOT IN ('waiting', 'waiting_baseline') AND is_test=0 ORDER BY occurred_at DESC""", (start_iso,))

    def _transactions(self, suffix, params) -> list[IncomingTransaction]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM transactions " + suffix, params).fetchall()
        items = []
        for row in rows:
            prefix = f"{row['provider']}:{row['asset']}:{row['wallet_id']}:{row['tx_id']}"
            legacy_event = row["tx_key"][len(prefix) + 1:] if row["tx_key"].startswith(prefix + ":") else ""
            status = "pending" if row["notification_state"] in {"waiting", "waiting_baseline"} else row["status"]
            items.append(IncomingTransaction(
                row["wallet_id"], row["provider"], row["asset"], row["tx_id"], Decimal(row["amount"]),
                row["confirmations"], datetime.fromisoformat(row["occurred_at"]),
                datetime.fromisoformat(row["first_seen_at"]), row["explorer_url"], bool(row["is_test"]),
                row["event_id"] if row["event_id"] is not None else legacy_event, status,
                Decimal(row["net"]) if row["net"] is not None else None,
                Decimal(row["fee"]) if row["fee"] is not None else None,
            ))
        return items
