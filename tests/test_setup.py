import importlib.util
import json
import os
from pathlib import Path

from dotenv import dotenv_values
import httpx
import pytest

spec = importlib.util.spec_from_file_location("configure", Path(__file__).parents[1] / "deploy/configure.py")
configure = importlib.util.module_from_spec(spec)
spec.loader.exec_module(configure)


def test_private_write_preserves_values_and_restricts_permissions(tmp_path):
    path = tmp_path / ".env"
    value = 'fixture$token"\\with#characters'
    configure.private_write(path, f"KEY={json.dumps(value)}\n")
    assert dotenv_values(path, interpolate=False)["KEY"] == value
    configure.private_write(path, "KEY=updated\n")
    assert path.read_text() == "KEY=updated\n"
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600


def test_failed_api_does_not_expose_credentials_or_provider_body():
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(401, text="response-secret"))) as client:
        with pytest.raises(configure.SetupError) as error:
            configure.api(client, "GET", "https://api.telegram.org/botprivate-token/getMe")
    assert "HTTP 401" in str(error.value)
    assert "private-token" not in str(error.value)
    assert "response-secret" not in str(error.value)


@pytest.mark.parametrize("response", [
    "https://example.test/callback?code=private-code&state=wrong",
    "https://wrong.test/callback?code=private-code&state=expected",
    "https://example.test/callback?code=private-code&state=expected&state=extra",
])
def test_oauth_rejects_wrong_state_or_callback_without_exposing_code(response):
    with pytest.raises(configure.SetupError) as error:
        configure.oauth_code("https://example.test/callback", "expected", response)
    assert "private-code" not in str(error.value)


def test_oauth_accepts_exact_redirect_and_state():
    assert configure.oauth_code(
        "http://127.0.0.1:8765/callback", "expected",
        "http://127.0.0.1:8765/callback?code=fixture-code&state=expected",
    ) == "fixture-code"


def test_telegram_setup_requires_owner_challenge_in_private_chat(monkeypatch, capsys):
    monkeypatch.setattr(configure, "secret", lambda _: "fixture-token")
    monkeypatch.setattr(configure.secrets, "token_hex", lambda _: "challenge")
    replies = iter(["LimiNodeTreasuryBot", ""])
    monkeypatch.setattr("builtins.input", lambda _: next(replies))

    def handle(request):
        if request.url.path.endswith("getMe"):
            return httpx.Response(200, json={"ok": True, "result": {
                "is_bot": True, "username": "LimiNodeTreasuryBot", "can_join_groups": False,
            }})
        return httpx.Response(200, json={"ok": True, "result": [
            {"message": {"text": "/setup_challenge", "chat": {"type": "group", "id": -1}, "from": {"id": 8}}},
            {"message": {"text": "/start", "chat": {"type": "private", "id": 9}, "from": {"id": 9}}},
            {"message": {"text": "/setup_challenge", "chat": {"type": "private", "id": 8}, "from": {"id": 8}}},
        ]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = configure.telegram(client)
    assert result == {"TELEGRAM_BOT_TOKEN": "fixture-token", "TELEGRAM_ADMIN_CHAT_ID": "8",
                      "TELEGRAM_ADMIN_USER_IDS": "8"}
    assert "fixture-token" not in capsys.readouterr().out


def test_telegram_rejects_contact_relay_token(monkeypatch):
    monkeypatch.setattr(configure, "secret", lambda _: "relay-fixture-token")
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
        "ok": True, "result": {"is_bot": True, "username": "LimiNodeContactBot"},
    }))) as client:
        with pytest.raises(configure.SetupError, match="separate Treasury"):
            configure.telegram(client)
