# Deployment on Ubuntu 24.04

Install the package once under `/opt/tg-payment-monitor` and create one
configuration directory per instance:

```text
/etc/tg-payment-monitor/liminode/config.yaml
/etc/tg-payment-monitor/liminode/.env       # mode 0600
/var/lib/tg-payment-monitor/liminode/monitor.sqlite3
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
