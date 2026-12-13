import asyncio
from dataclasses import replace

from test_monitor import settings
from tg_payment_monitor.cli import _check_sources
from tg_payment_monitor.config import Wallet
from tg_payment_monitor.providers import ProviderError


def test_check_sources_skips_shared_provider_cooldown_without_touching_storage(tmp_path, monkeypatch, capsys):
    import tg_payment_monitor.monitor as module
    calls = []

    class LimitedProvider:
        async def read(self, wallet):
            calls.append(wallet.id)
            raise ProviderError("Rate limited", status="rate_limited", retry_after=300)

    monkeypatch.setattr(module, "source_for", lambda *args: LimitedProvider())
    config = replace(settings(tmp_path), ethereum_api_key="fixture", tron_api_key="fixture",
                     wallets=(Wallet("eth", "ethereum", "fixture"),
                              Wallet("erc20", "ethereum", "fixture"),
                              Wallet("trx", "tron", "fixture"),
                              Wallet("trc20", "tron", "fixture")))
    assert asyncio.run(_check_sources(config)) is False
    assert calls == ["eth", "trx"]
    assert capsys.readouterr().out.count("provider cooldown active") == 2
    assert not (tmp_path / "monitor.sqlite3").exists()
