# Deployment on Ubuntu 24.04

Install the package once under `/opt/tg-payment-monitor` and create one
configuration directory per instance:

```text
/etc/tg-payment-monitor/liminode/config.yaml
/etc/tg-payment-monitor/liminode/.env       # mode 0600
/var/lib/tg-payment-monitor/liminode/monitor.sqlite3
/var/lib/tg-payment-monitor/liminode/donationalerts-tokens.json # mode 0600
```

Use a dedicated unprivileged user. Wallet addresses are public, but Telegram
tokens and provider API keys are secrets. Do not place the `.env` file in the
repository or expose the SQLite database through a web server.

The service should use `Restart=on-failure`, bounded memory/CPU limits and
`NoNewPrivileges=true`. Back up SQLite while stopped and test restoration. No
HTTP listener is required: the monitor polls providers and Telegram long
polling runs from the same process.

The bot is monitoring-only. Never add a seed phrase, spending key, private
key, exchange withdrawal credential or Monero spend key to its configuration.

After the service has been accepted and started, use the owner's private chat
for read-only diagnostics:

* `/ping` checks Telegram responsiveness and does not call payment providers.
* `/health` reports uptime, SQLite, the current poll cycle, source counts,
  rate limits and pending or uncertain notifications.
* `/status` shows each source's last successful poll, including while a source
  is temporarily unavailable.
* `/balance` shows the observation age and marks snapshots older than two poll
  intervals as `STALE`.
* `/refresh` runs one serialized read-only poll and reports partial results;
  an overlapping request is refused.

The command menu is registered through Telegram Bot API at startup. If that
registration fails, the service continues and the commands remain available
by name. Do not start the unit merely to test these commands before the owner
has accepted the candidate.

To prepare a fresh instance, create the `tg-payment-liminode` system user,
`/etc/tg-payment-monitor/liminode` and `/var/lib/tg-payment-monitor/liminode`,
grant the user read access to its configuration and exclusive write access to
its state, and create a Python 3.12 virtual environment in
`/opt/tg-payment-monitor/.venv`. Install from the exact reviewed commit with
`/opt/tg-payment-monitor/.venv/bin/python -m pip install /path/to/checkout`.
Use an independent Telegram bot token for this instance.

After review, use `--check-config` and the [read-only provider check](active-support-sources.md).
The [owner setup and joint qualification guide](qualification.ru.md) gives the
credential sequence and private-chat policy. Qualify PR #1 and #2 together.
The unit in `deploy/systemd/tg-payment-monitor@.service` runs the service with
no public port. Install and start `tg-payment-monitor@liminode.service` only
after accepting the candidate and choosing the configured sources. When
upgrading, take a SQLite backup and retain the prior package. If rollback
requires restoring SQLite, preserve the current database and review queued and
sent events before replaying: an older backup cannot reflect deliveries after
the backup.
