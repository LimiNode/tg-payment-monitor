import asyncio
import json
from dataclasses import replace
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest

from test_monitor import settings
from tg_payment_monitor.config import Wallet
from tg_payment_monitor.donations import DonatePayProvider, DonationAlertsProvider
from tg_payment_monitor.providers import ProviderError


def test_donatepay_follows_id_pagination_and_keeps_only_financial_donations(tmp_path):
    seen = []

    def row(id, **fields):
        return {"id": id, "type": "donation", "status": "success", "sum": "1.20",
                "to_cash": "1.05", "commission": "0.15", "created_at": "2026-12-01T10:00:00+03:00",
                "currency": "USD", **fields}

    def response(request):
        assert request.method == "GET"
        assert request.url.host == "donatepay.ru"
        assert request.url.params["access_token"] == "fixture-token"
        if request.url.path.endswith("/user"):
            return httpx.Response(200, json={"status": "success", "data": {"balance": "101.25"}})
        before = request.url.params.get("before")
        seen.append(before)
        if before is None:
            data = [row(100), row(99, type="cashout"), row(98, status="user"), row(97, status="wait"),
                    row(96, status="cancel")] + [row(id, type="cashout") for id in range(95, 75, -1)]
        else:
            data = [row(75, currency="RUB"), row(74, status="refunded")]
        return httpx.Response(200, json={"status": "success", "data": data})

    async def run():
        config = replace(settings(tmp_path), donatepay_token="fixture-token")
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            return await DonatePayProvider(client, config).read(Wallet("dp", "donatepay", "", "RUB"))

    balance, donations = asyncio.run(run())
    assert seen == [None, "76"]
    assert balance.balance == Decimal("101.25")
    assert [(tx.tx_id, tx.status, tx.asset) for tx in donations] == [
        ("100", "confirmed", "USD"), ("96", "cancelled", "USD"),
        ("75", "confirmed", "RUB"), ("74", "refunded", "USD"),
    ]
    assert donations[0].occurred_at.isoformat() == "2026-12-01T07:00:00+00:00"
    assert (donations[0].amount, donations[0].net, donations[0].fee) == (
        Decimal("1.20"), Decimal("1.05"), Decimal("0.15"),
    )


def test_donation_alerts_refresh_survives_restart_and_paginates(tmp_path):
    path = tmp_path / "tokens.json"
    path.write_text('{"access_token":"expired","refresh_token":"old-refresh"}', encoding="utf-8")
    path.chmod(0o600)
    history = []

    def response(request):
        if request.method == "POST":
            assert request.url.path == "/oauth/token"
            body = parse_qs(request.content.decode())
            assert body["grant_type"] == ["refresh_token"]
            assert body["refresh_token"] == ["old-refresh"]
            history.append("refresh")
            return httpx.Response(200, json={"access_token": "new-access", "refresh_token": "rotated"})
        page = int(request.url.params["page"])
        if request.headers["Authorization"] == "Bearer expired":
            return httpx.Response(401)
        assert request.headers["Authorization"] == "Bearer new-access"
        history.append(page)
        row = {"id": page, "amount": "5.25", "currency": "USD", "created_at": "2026-12-01T00:00:00Z",
               "message_type": "text" if page == 1 else "audio", "name": "Donations",
               "username": "donor-identifying-field", "message": "personal message"}
        return httpx.Response(200, json={"data": [row, {**row, "id": 9, "is_test": True},
                                                 {**row, "id": 8, "name": "Custom Alerts"}],
                                         "meta": {"current_page": page, "last_page": 2}})

    async def run():
        config = replace(settings(tmp_path), donationalerts_token_file=path,
                         donationalerts_client_id="application-id", donationalerts_client_secret="fixture-secret")
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            provider = DonationAlertsProvider(client, config)
            source = Wallet("da", "donationalerts", "")
            return [await provider.read(source), await DonationAlertsProvider(client, config).read(source)]

    for snapshot, donations in asyncio.run(run()):
        assert snapshot.balance is None
        assert [tx.tx_id for tx in donations] == ["1", "2"]
        assert "donor-identifying-field" not in repr(donations)
    assert history == ["refresh", 1, 2, 1, 2]
    assert json.loads(path.read_text(encoding="utf-8"))["refresh_token"] == "rotated"


@pytest.mark.parametrize(("http_status", "error"), [(401, "Authorization required"), (429, "Rate limited")])
def test_donatepay_returns_safe_health_status(tmp_path, http_status, error):
    async def run():
        config = replace(settings(tmp_path), donatepay_token="secret-in-query")
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(http_status, text="secret-in-response")
        )) as client:
            await DonatePayProvider(client, config).read(Wallet("dp", "donatepay", ""))
    with pytest.raises(ProviderError, match=f"^{error}$"):
        asyncio.run(run())
