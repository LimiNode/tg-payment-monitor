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
