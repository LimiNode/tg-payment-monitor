#!/usr/bin/env python3
"""Interactive, owner-run setup. Never start the monitor or print credentials."""
import argparse
import getpass
import json
import logging
import os
from pathlib import Path
import secrets
import sys
import tempfile
from urllib.parse import parse_qs, urlencode, urlsplit
import warnings

from dotenv import dotenv_values
import httpx
import yaml


class SetupError(ValueError):
    pass


def private_write(path, text):
    path = Path(path)
    if path.is_symlink():
        raise SetupError("Refusing a symlink destination.")
    owner = path.stat() if path.exists() else path.parent.stat()
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as file:
            temporary = Path(file.name)
            os.chmod(temporary, 0o600)
            if os.name == "posix":
                os.chown(temporary, owner.st_uid, owner.st_gid)
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def api(client, method, url, **kwargs):
    try:
        response = client.request(method, url, **kwargs)
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.is_error:
            error = data.get("error") if isinstance(data, dict) else None
            description = data.get("error_description") if isinstance(data, dict) else None
            safe = ": ".join(part for part in (str(error) if error else None, str(description) if description else None) if part)
            raise SetupError(f"API request failed (HTTP {response.status_code}{': ' + safe if safe else ''}).")
        if not isinstance(data, dict):
            raise ValueError
        return data
    except SetupError:
        raise
    except (httpx.HTTPError, ValueError):
        raise SetupError("API request failed. Check the credentials and connection.") from None


def secret(prompt):
    value = getpass.getpass(prompt).strip()
    if not value or any(char in value for char in "\r\n\x00"):
        raise SetupError("A nonempty single-line value is required.")
    return value


def telegram(client):
    token = secret("Telegram bot token (hidden): ")
    base = f"https://api.telegram.org/bot{token}/"
    identity = api(client, "GET", base + "getMe")
    bot = identity.get("result", {})
    if identity.get("ok") is not True or bot.get("is_bot") is not True:
        raise SetupError("Telegram did not confirm a bot identity.")
    username = bot.get("username", "")
    if str(username).lower() == "liminodecontactbot":
        raise SetupError("Use the separate Treasury bot token, not the Contact Relay token.")
    print(f"Bot account: @{username}")
    if bot.get("can_join_groups"):
        print("In BotFather, set Allow Groups to No for this bot.")
    if input("Type that bot username to confirm it is LimiNode Treasury: ").strip().lstrip("@") != username:
        raise SetupError("Bot identity was not confirmed.")
    challenge = "/setup_" + secrets.token_hex(8)
    print(f"Send {challenge} to @{username} in your private Telegram chat.")
    input("Press Enter after sending it: ")
    updates = api(client, "GET", base + "getUpdates", params={"limit": 100, "timeout": 0})
    if updates.get("ok") is not True or not isinstance(updates.get("result"), list):
        raise SetupError("Telegram update history is unavailable.")
    owners = set()
    for update in updates["result"]:
        message = update.get("message", {})
        chat, sender = message.get("chat", {}), message.get("from", {})
        if (message.get("text") == challenge and chat.get("type") == "private"
                and type(chat.get("id")) is int and chat["id"] > 0 and sender.get("id") == chat["id"]):
            owners.add(chat["id"])
    if len(owners) != 1:
        raise SetupError("The private confirmation message was not found uniquely. Retry without starting the bot.")
    owner = str(owners.pop())
    return {"TELEGRAM_BOT_TOKEN": token, "TELEGRAM_ADMIN_CHAT_ID": owner, "TELEGRAM_ADMIN_USER_IDS": owner}


def oauth_code(redirect, state, response):
    expected, actual = urlsplit(redirect), urlsplit(response)
    if ((actual.scheme, actual.netloc, actual.path) != (expected.scheme, expected.netloc, expected.path)
            or actual.fragment):
        raise SetupError("The callback does not match the registered redirect URI.")
    query = parse_qs(actual.query)
    if query.get("state") != [state] or len(query.get("code", [])) != 1 or "error" in query:
        raise SetupError("OAuth state or authorization code is invalid.")
    return query["code"][0]


def donationalerts(client):
    client_id = secret("DonationAlerts client ID (hidden): ")
    client_secret = secret("DonationAlerts client secret (hidden): ")
    redirect = input("Exact registered redirect URI: ").strip()
    uri = urlsplit(redirect)
    if not uri.netloc or uri.query or uri.fragment or not (
        uri.scheme == "https" or uri.scheme == "http" and uri.hostname in {"localhost", "127.0.0.1"}
    ):
        raise SetupError("Use the registered HTTPS or loopback redirect URI without a query or fragment.")
    state = secrets.token_urlsafe(32)
    print("Open this URL in your browser and authorize only donation history:")
    print("https://www.donationalerts.com/oauth/authorize?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect, "response_type": "code",
        "scope": "oauth-donation-index", "state": state,
    }))
    code = oauth_code(redirect, state, secret("Paste the final callback URL (hidden): "))
    tokens = api(client, "POST", "https://www.donationalerts.com/oauth/token", data={
        "grant_type": "authorization_code", "client_id": client_id,
        "client_secret": client_secret, "redirect_uri": redirect, "code": code,
        "scope": "oauth-donation-index",
    })
    if any(not isinstance(tokens.get(key), str) or not tokens[key] for key in ("access_token", "refresh_token")):
        raise SetupError("The OAuth response did not contain both tokens.")
    return ({"DONATIONALERTS_CLIENT_ID": client_id, "DONATIONALERTS_CLIENT_SECRET": client_secret},
            {key: tokens[key] for key in ("access_token", "refresh_token")})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=["telegram", "etherscan", "trongrid", "donatepay", "donationalerts"])
    parser.add_argument("--env", type=Path, default=Path("/etc/tg-payment-monitor/liminode/.env"))
    parser.add_argument("--config", type=Path, default=Path("/etc/tg-payment-monitor/liminode/config.yaml"))
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.error("Use an interactive SSH terminal for hidden credential entry.")
    warnings.simplefilter("error", getpass.GetPassWarning)
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        if args.env.is_symlink() or args.config.is_symlink():
            raise SetupError("Refusing symlink configuration files.")
        values = {key: value or "" for key, value in dotenv_values(args.env, interpolate=False).items()}
        config = yaml.safe_load(args.config.read_text(encoding="utf-8"))
        with httpx.Client(timeout=20, follow_redirects=False) as client:
            if args.provider == "telegram":
                values.update(telegram(client))
            elif args.provider == "donationalerts":
                credentials, tokens = donationalerts(client)
                path = Path(config["providers"]["donationalerts"]["token_file"])
                if not path.is_absolute():
                    raise SetupError("Configure an absolute OAuth token file path.")
                private_write(path, json.dumps(tokens) + "\n")
                values.update(credentials)
            else:
                key = {"etherscan": "ETHEREUM_API_KEY", "trongrid": "TRON_API_KEY", "donatepay": "DONATEPAY_TOKEN"}[args.provider]
                values[key] = secret(f"{key} (hidden): ")
        private_write(args.env, "".join(f"{key}={json.dumps(value, ensure_ascii=False)}\n" for key, value in values.items()))
        provider = {"etherscan": "ethereum", "trongrid": "tron"}.get(args.provider, args.provider)
        for wallet in config["wallets"]:
            if wallet["provider"] == provider:
                wallet["enabled"] = True
        private_write(args.config, yaml.safe_dump(config, allow_unicode=True, sort_keys=False))
        print("Credentials saved. Run --check-sources before accepting this source. The service remains stopped.")
    except (SetupError, getpass.GetPassWarning) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except Exception:
        print("Setup failed. Check configuration paths, permissions and API access. Credentials were not printed.", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
