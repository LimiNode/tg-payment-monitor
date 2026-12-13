# Corrective qualification · 14 December 2026 (Moscow)

Status: code qualified; provider qualification **PARTIAL**. No production start,
merge or release is authorized by this report.

## Exact code candidate

- Source commit: `e0fa9a60a35b66296dfc7e59dc8f6e3eaae3ea8c`.
- Source archive SHA256: `949d8eb707a5e676baba3ffa00a9f728a55e7219fbdff0f3ea537bda4ffc0c17`;
  local and VPS hashes match.
- VPS candidate: `/opt/tg-payment-monitor/candidates/e0fa9a60a35b66296dfc7e59dc8f6e3eaae3ea8c`.
  The installed service package and unit were not replaced.

The scheduled loop now skips an overlapping manual refresh instead of
terminating supervision. Health uses monotonic cycle timestamps, bounded
startup and cycle budgets, and the last cycle error. All SQLite health and
queue reads use a protected diagnostic path; failed reads return `N/A`.

## Checks

| Environment | Result |
| --- | --- |
| Local Windows, Python 3.14 | 70 tests PASS; compileall PASS; example config check PASS; diff whitespace check PASS |
| VPS Ubuntu, Python 3.12.3, service account | 70 tests PASS; compileall PASS; owner config check PASS |
| systemd template verification | PASS; no unit reload or start |

The tests cover real `PaymentMonitor.run()` overlapping a manual poll, the
Telegram supervisor continuing after `/refresh`, first and later stuck polls,
stale heartbeat, failed SQLite and queue reads, HEALTHY/DEGRADED states, pacing
shared across source instances, provider cooldown expiry, and a delayed silent
baseline. Existing persistence, restart, OAuth rotation and authorization
tests remain enabled. No tests send real Telegram messages or payments.

Hosted CI evidence is recorded against the final PR HEAD in the PR description;
results from earlier commits must not be reported as a PASS for a new HEAD.

## One bounded provider check

Executed on the VPS at `2026-12-13 21:36:37 UTC` (14 December, 00:36:37 Moscow),
using the candidate's `src` through `PYTHONPATH`, the installed virtualenv, and
the existing owner config. `--check-sources` completed in 6.55 seconds with exit
code 1, without opening SQLite or connecting to Telegram. No automatic retry
or credential re-entry was performed.

| Source | Result | Persisted baseline |
| --- | --- | --- |
| `liminode-btc` | read succeeded, 0 operations | NOT_INITIALIZED |
| `liminode-eth` | rate limited | NOT_INITIALIZED |
| `liminode-usdt-erc20` | skipped: Ethereum provider cooldown, 120s | NOT_INITIALIZED |
| `liminode-usdc-erc20` | skipped: Ethereum provider cooldown, 120s | NOT_INITIALIZED |
| `liminode-trx` | rate limited | NOT_INITIALIZED |
| `liminode-usdt-trc20` | skipped: TRON provider cooldown, 120s | NOT_INITIALIZED |
| `liminode-donatepay` | read succeeded, 0 operations | NOT_INITIALIZED |
| `liminode-donationalerts` | read succeeded, 0 operations | NOT_INITIALIZED |

Pacing remains 360ms for Etherscan and 100ms for TronGrid. Deterministic tests
verify spacing, but the live run **does not demonstrate that pacing removes
provider restrictions**. Cooldown prevented further requests to each limited
provider in this run. A separate CLI invocation starts a new cooldown context;
do not repeatedly rerun the command during a provider limit window.

## Baseline and acceptance gate

All eight configured sources are enabled and have configured credentials.
The production SQLite file does not exist: no checkpoint or baseline has been
created for any source. A successful read-only check is not a persisted poll.
The configured sync mode is `baseline`, poll interval 120s, request timeout
20s. For this instance health budgets are 240s idle and 960s for a full cycle.

Before a controlled first start, obtain successful qualification for all
enabled sources, or an explicit owner decision to exclude the unavailable
ones. Reconcile history and establish each accepted source's baseline under
observation. A first success after an outage still imports the intervening
history silently; the application logs the source and imported count to make
that event visible. Check it privately against the provider account. The
operator must not assume that unavailable or skipped sources had no receipts.
No source was disabled automatically during this pass.

## VPS state after qualification

- Treasury: `ActiveState=inactive`, `UnitFileState=disabled`, `NRestarts=0`.
- Config environment and DonationAlerts token file: mode `0600`; token fields
  are present. No secret values were copied to reports or Git.
- Nginx and Contact Relay are active. Umami app and database containers are
  healthy. Their configuration was not changed.
- No Telegram notification, Bot API menu update, real payment or financial
  operation was performed. Umami production tracking remains outside this pass.
