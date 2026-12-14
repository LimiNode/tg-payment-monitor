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

`/health` treats a cycle still running within the configured request budget as
healthy, reports `STARTING` before the first completed cycle, and reports
`UNHEALTHY` after the larger of two poll intervals or six request timeouts per
enabled source. A completed cycle that is older than two poll intervals is
also unhealthy. The age calculation uses a monotonic clock and is not affected
by wall-clock adjustments.

Both thresholds have a minimum of 60 seconds. With 8 enabled sources, a 120s
poll interval and a 15s request timeout, a full cycle may run for 720s; an idle
monitor must finish another cycle within 240s. These are diagnostic deadlines,
not API timeouts or automatic restarts. A large paginated initial history may
exceed the budget; investigate it and finish baseline qualification before
accepting the instance. A cycle error keeps health `UNHEALTHY` until a later
cycle completes successfully. SQLite failures return unknown queue counts as
`N/A`, never as zero.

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

## systemd operations

Use the following commands only after the owner accepts the candidate. Keep
the unit disabled and inactive during qualification:

```sh
sudo systemctl start tg-payment-monitor@liminode.service
sudo systemctl stop tg-payment-monitor@liminode.service
sudo systemctl restart tg-payment-monitor@liminode.service
sudo systemctl status --no-pager tg-payment-monitor@liminode.service
sudo systemctl show tg-payment-monitor@liminode.service -p ActiveState -p UnitFileState -p NRestarts
sudo journalctl -u tg-payment-monitor@liminode.service --since '30 minutes ago' --no-pager
```

`start` does not enable boot startup. Enable it only after the controlled start
and private-chat acceptance. The application supervises both the monitor and
Telegram polling tasks; an unexpected fatal task failure stops its peer and
systemd can restart the process. An overlapping manual refresh is expected and
does not stop either task.

Before enabling notifications, qualify every enabled source. A source without
a persisted checkpoint will establish a silent baseline on its first success,
even if that success occurs days later. The log explicitly records this event
and the imported operation count. Check that history privately against the
provider account; do not assume there were no receipts while it was down.
If a source cannot be qualified, obtain an explicit owner decision to exclude
it, record the exclusion and reconcile that interval before connecting it.
Do not delete SQLite or OAuth state to retry a provider error.
