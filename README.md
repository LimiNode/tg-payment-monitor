# tg-payment-monitor

Read-only self-hosted Telegram bot for monitoring cryptocurrency wallets,
donations and payment services. It never stores seed phrases, spending keys,
private keys or withdrawal credentials and cannot sign transactions.

## Supported sources

- Bitcoin address balance and incoming transactions through mempool.space.
- Ethereum native balance and incoming transfers, and ERC-20 USDT/USDC via Etherscan.
- TRX and TRC-20 incoming transactions through TronGrid, filtered by the
  configured token contract address.
- SQLite transaction deduplication and balance snapshots.
- DonatePay.ru and DonationAlerts history adapters for the published support options.
- Telegram `/ping`, `/health`, `/balance`, `/income`, `/today`, `/month`,
  `/status`, `/refresh`, `/uncertain [PAGE]` and `/recover KEY` commands in the
  configured private owner chat. `/ping` is local to the bot; `/health` reports
  SQLite, poll-cycle, source and notification-queue state without contacting
  payment APIs.
- YAML behavior configuration and `.env` secrets, suitable for independent
  instances under systemd.

See [source setup and qualification](docs/active-support-sources.md) for API
credentials, authenticated checks still needed and the deferred Monero
watch-only stage. Accounting uses provider transactions and movement events.

## Quick start

```sh
python3.12 -m venv .venv
. .venv/bin/activate
pip install -e '.[test]'
cp examples/config.example.yaml config.yaml
cp examples/.env.example .env
tg-payment-monitor --config config.yaml --env .env --check-config --allow-missing-secrets
tg-payment-monitor --config config.yaml --env .env
```

Put only secrets and Telegram IDs in `.env`. Keep public wallet addresses and
provider URLs in `config.yaml`. Replace every example address before starting.
For Ethereum and TRON, fill the corresponding provider API key. API keys are
not printed by config checks or logs.

## Wallet configuration

Each wallet has a stable local `id`, a provider, a public address and an asset.
TRC-20 wallets must specify the exact token contract address; the token name is
never used as an allowlist. `confirmations_required` controls when an incoming
transaction is notified. A transaction is deduplicated by provider, asset,
wallet, transaction ID and token event index where available. Stored
`occurred_at` comes from the provider; `first_seen_at` records discovery by
this instance.

The default `sync.initial_mode: resume` silently records existing history
on first contact with a source and resumes when a checkpoint exists.
`backfill` can notify for historical receipts and requires explicit review.

## Telegram security

Commands require the configured private `TELEGRAM_ADMIN_CHAT_ID` and the
sender's membership in `TELEGRAM_ADMIN_USER_IDS`. The chat ID must be the
owner's positive user ID. Notifications go to that same private chat. The
bot is monitoring-only. Do not give it a seed phrase, private key, view-spend
key or exchange withdrawal token. The Monero view key is intentionally not
implemented in this beta; a future view-only integration must protect it as a
confidential credential.

## Independent RPC balances (optional)

Set `providers.ethereum.balance_rpc_url` and/or
`providers.tron.balance_rpc_url` to use an independent mainnet node for balances.
For example, PublicNode exposes `https://ethereum-rpc.publicnode.com` and
`https://tron-solidity-rpc.publicnode.com`. With these options, Etherscan and
TronGrid are used for history and its metadata only. Unset options retain the
original combined reads. Token sources require exact contracts and configured
`token_decimals`; decimals are verified on the RPC contract before reading.

A failed history scan or history cooldown does not block a fresh RPC balance.
A failed RPC read preserves the previous balance while history can continue.
`/status`, `/health`, `/balance` and `/refresh` distinguish the two paths.
Balance updates never create transactions, notifications or history checkpoints.
`--check-sources` checks both paths independently without opening SQLite.
See [qualification and limits](docs/rpc-balances.ru.md) before enabling this option.

## Multiple instances and deployment

Use one `.env`, YAML file and SQLite path per project. Run each instance under
its own unprivileged system user and systemd service. A template unit can use
`tg-payment-monitor@%i`, with code under `/opt/tg-payment-monitor`, config under
`/etc/tg-payment-monitor/<instance>/` and state under
`/var/lib/tg-payment-monitor/<instance>/`. See `docs/deployment.md`.

## Known limits

Provider APIs can be unavailable, rate-limited or eventually consistent. The
bot logs provider failures and keeps the last successful balance; it does not
invent a zero balance. Scans are bounded and use provider pagination; the
SQLite checkpoint advances only after a successful provider read. A Telegram
timeout is recorded as `uncertain` and is never replayed automatically; an
operator must explicitly recover it. No exactly-once Telegram notification
guarantee is claimed across a network failure. `/balance` marks snapshots older
than two poll intervals as `STALE`; `/status` retains the last successful poll
while a provider is rate-limited or unavailable. `/refresh` reports partial
results and refuses an overlapping cycle. TronGrid requests are paced in the
adapter, but provider limits can still require a later retry. Etherscan spacing
is 600ms, TronGrid history 1100ms, and independent RPC 1100ms per shared client.
These are conservative floors, not guarantees against account-wide or daily
limits; cooldown still applies separately to RPC and history. `/health` uses
monotonic heartbeat timestamps: a running cycle is allowed up to the larger of
two poll intervals or six request timeouts per enabled source; an idle monitor
is unhealthy after two poll intervals without a completed cycle (minimum 60s
for either threshold). A cycle error remains unhealthy until a successful
cycle completes; unknown SQLite queue counts are shown as `N/A`. Scheduled
polls skip a busy manual refresh and continue at the next interval.

Qualify all enabled sources before the first start. A source's first successful
scan silently imports history even after a prolonged initial outage; that
baseline and its operation count are logged for reconciliation. Do not treat
an unavailable source as having no receipts. `--check-sources` honours
per-provider cooldown in its own run and makes no automatic retries.

## Development

```sh
pytest -q
python -m compileall -q src tests
```

Tests use deterministic fake providers and never contact a blockchain or
Telegram.

## Owner interface and languages

[English/Russian localization, help and refresh feedback](docs/localization.md).
