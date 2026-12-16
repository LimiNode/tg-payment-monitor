# Changelog

## 0.1.0 — prepared; publication pending owner approval

First release preparation for the read-only Telegram payment monitor.

- Monitor Bitcoin, Ethereum native/ERC-20 and TRON native/TRC-20 incoming
  transactions, plus DonatePay and DonationAlerts history.
- Read Ethereum/TRON balances independently through qualified RPC endpoints;
  balance observations do not create receipts, notifications or history checkpoints.
- Persist silent first-sync baselines, checkpoints, exact Decimal amounts and
  transaction/event identifiers in SQLite. Rate limits use provider pacing and
  cooldown without accelerating concurrent requests.
- Track pending, sending, sent and uncertain Telegram deliveries. Interrupted or
  ambiguous sends are not blindly retried; owner recovery can duplicate an
  already-delivered notification and requires history reconciliation.
- Restrict commands and language callbacks to the configured private owner chat.
  Add EN/RU help, persistent language choice and chat-scoped command menus.
- Acknowledge `/refresh` before provider work, serialize it with scheduled polling,
  edit one progress message and attempt one bounded final send if editing fails.
- Provide `/ping` independent of SQLite/provider access, monotonic service health,
  readable uptime and explicit unsupported DonationAlerts balances.

No spending or withdrawal functionality is included. This package preparation
neither publishes a release nor enables boot autostart. See
[qualification and limitations](docs/releases/v0.1.0.md).
