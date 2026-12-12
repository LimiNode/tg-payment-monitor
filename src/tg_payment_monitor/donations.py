from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from .config import Settings, Wallet
from .models import IncomingTransaction, WalletSnapshot, now_utc
from .providers import BaseProvider, ProviderError

PAY = "https://donatepay.ru/api/v1"
ALERTS = "https://www.donationalerts.com"


def _date(value, zone: str) -> datetime:
    date = datetime.fromisoformat(value)
    if date.tzinfo is None:
        if not zone:
            raise ProviderError("Configure the donation API timezone for timestamps without an offset")
        date = date.replace(tzinfo=ZoneInfo(zone))
        if date.utcoffset() != date.replace(fold=1).utcoffset():
            raise ProviderError("Donation API provided an ambiguous local timestamp")
    return date.astimezone(timezone.utc)


def _amount(value) -> Decimal:
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise ValueError
    return number


def _id(value) -> int:
    if isinstance(value, bool) or not str(value).isascii() or not str(value).isdigit():
        raise ValueError
    number = int(value)
    if number <= 0:
        raise ValueError
    return number


def _currency(value) -> str:
    if not isinstance(value, str) or not value.isascii() or not value.isalpha() or not 3 <= len(value) <= 8:
        raise ValueError
    return value.upper()


def _cutoff(checkpoint: str | None) -> datetime:
    if checkpoint:
        return datetime.fromisoformat(checkpoint) - timedelta(days=7)
    return datetime.min.replace(tzinfo=timezone.utc)


class DonatePayProvider(BaseProvider):
    def __init__(self, client: httpx.AsyncClient, settings: Settings):
        super().__init__(client)
        self.settings = settings

    async def _resource(self, resource, **params):
        result = await self._get(f"{PAY}/{resource}", params={"access_token": self.settings.donatepay_token, **params})
        if result.get("status") != "success":
            message = str(result.get("message", "")).lower()
            if "token" in message:
                raise ProviderError("Authorization required", status="authorization_required")
            raise ProviderError("DonatePay rejected the request")
        return result["data"]

    async def read(self, wallet: Wallet, *, checkpoint: str | None = None):
        started = now_utc()
        transactions = []
        cutoff = _cutoff(checkpoint)
        before = None
        for _ in range(100):
            params = {"before": before} if before is not None else {}
            rows = await self._resource("transactions", limit=25, order="desc", **params)
            if not isinstance(rows, list):
                raise ProviderError("Invalid DonatePay transaction list")
            if not rows:
                break
            ids = [_id(row["id"]) for row in rows]
            if ids != sorted(set(ids), reverse=True) or (before is not None and ids[0] >= before):
                raise ProviderError("DonatePay pagination did not advance")
            for row, row_id in zip(rows, ids):
                status = row.get("status")
                if row.get("type") != "donation" or status not in {"success", "cancel", "refund", "refunded"}:
                    continue
                occurred = _date(row["created_at"], self.settings.donatepay_timezone)
                amount = _amount(row["sum"])
                transactions.append(IncomingTransaction(
                    wallet.id, wallet.provider, _currency(row["currency"]), str(row_id), amount,
                    1, occurred, started, status={"success": "confirmed", "cancel": "cancelled"}.get(status, "refunded"),
                    net=_amount(row["to_cash"]) if row.get("to_cash") is not None else None,
                    fee=_amount(row["commission"]) if row.get("commission") is not None else None,
                ))
            if len(rows) < 25 or all(
                _date(row["created_at"], self.settings.donatepay_timezone) < cutoff for row in rows
            ):
                break
            before = ids[-1]
        else:
            raise ProviderError("DonatePay history exceeded the page limit")
        balance = None
        if wallet.asset != "native":
            account = await self._resource("user")
            balance = _amount(account["balance"])
        return WalletSnapshot(wallet.id, wallet.provider, wallet.asset, balance, started), transactions


class DonationAlertsProvider(BaseProvider):
    def __init__(self, client: httpx.AsyncClient, settings: Settings):
        super().__init__(client)
        self.settings = settings

    def _tokens(self) -> dict:
        path = self.settings.donationalerts_token_file
        try:
            if path is None or path.is_symlink() or (os.name == "posix" and path.stat().st_mode & 0o077):
                raise OSError
            tokens = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(tokens, dict) or not isinstance(tokens.get("refresh_token"), str) or not tokens["refresh_token"]:
                raise ValueError
            return tokens
        except (OSError, ValueError):
            raise ProviderError("Check the OAuth token file and its permissions", status="authorization_required") from None

    def _save(self, tokens: dict) -> None:
        path = self.settings.donationalerts_token_file
        assert path is not None
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as file:
                temporary = Path(file.name)
                json.dump(tokens, file)
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(path)
        except OSError:
            raise ProviderError("Could not save refreshed DonationAlerts credentials") from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    async def _refresh(self, tokens: dict) -> dict:
        result = await self._post(ALERTS + "/oauth/token", data={
            "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
            "client_id": self.settings.donationalerts_client_id,
            "client_secret": self.settings.donationalerts_client_secret,
        })
        access = result.get("access_token")
        refresh = result.get("refresh_token", tokens["refresh_token"])
        if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
            raise ProviderError("Invalid OAuth refresh response", status="authorization_required")
        tokens = {"access_token": access, "refresh_token": refresh}
        self._save(tokens)
        return tokens

    async def read(self, wallet: Wallet, *, checkpoint: str | None = None):
        started = now_utc()
        tokens = self._tokens()
        refreshed = False
        transactions = []
        cutoff = _cutoff(checkpoint)
        url = ALERTS + "/api/v1/alerts/donations"
        for page in range(1, 101):
            if not tokens.get("access_token"):
                tokens = await self._refresh(tokens)
                refreshed = True
            try:
                data = await self._get(url, params={"page": page},
                                       headers={"Authorization": f"Bearer {tokens['access_token']}"})
            except ProviderError as exc:
                if refreshed or exc.status != "authorization_required":
                    raise
                refreshed = True
                tokens = await self._refresh(tokens)
                data = await self._get(url, params={"page": page},
                                       headers={"Authorization": f"Bearer {tokens['access_token']}"})
            rows, meta = data["data"], data["meta"]
            if not isinstance(rows, list) or int(meta["current_page"]) != page:
                raise ProviderError("DonationAlerts pagination did not advance")
            for row in rows:
                # "name" is the alert category. "message_type" is text/audio.
                if row.get("is_test") or row.get("name") != "Donations":
                    continue
                if row.get("status") not in {None, "success", "confirmed", "cancelled", "refunded"}:
                    continue
                transactions.append(IncomingTransaction(
                    wallet.id, wallet.provider, _currency(row["currency"]), str(_id(row["id"])),
                    _amount(row["amount"]), 1, _date(row["created_at"], self.settings.donationalerts_timezone),
                    started, status=row["status"] if row.get("status") in {"cancelled", "refunded"} else "confirmed",
                ))
            if page >= int(meta["last_page"]) or (rows and all(
                _date(row["created_at"], self.settings.donationalerts_timezone) < cutoff for row in rows
            )):
                break
        else:
            raise ProviderError("DonationAlerts history exceeded the page limit")
        return WalletSnapshot(wallet.id, wallet.provider, wallet.asset, None, started), transactions
