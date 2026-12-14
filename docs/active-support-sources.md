# LimiNode Lab support sources

The public [support page](https://liminode.github.io/support/) lists DonatePay,
DonationAlerts, BTC, ETH, Ethereum USDT/USDC, TRX, TRON USDT and XMR.
The example configuration covers those sources except XMR. Each chain entry
must use the public address for its network. Keep the existing source IDs when
upgrading an instance; they are part of the stored identity.

| Source | Read-only coverage | Prerequisite |
|---|---|---|
| BTC | Mined incoming net UTXO movements, confirmed balance, block-depth confirmation and Esplora pagination | Public address |
| ETH | Incoming top-level native transfers and successful indexed internal transfers, plus account balance through Etherscan v2 | Etherscan key |
| USDT / USDC ERC-20 | Ethereum mainnet contract balance and incoming Transfer logs; position within the receipt distinguishes transfers in one transaction | Etherscan key, exact contract and decimals |
| TRX | Incoming native transfers, contract call value and successful indexed internal transfers, balance and solidified history | TronGrid key |
| USDT TRC-20 | Mainnet contract balance via constant call and solidified receipt Transfer logs | TronGrid key, exact contract and decimals |
| DonatePay.ru | Read-only account and transaction history; gross, net and fee when returned; withdrawals, waiting and test operations excluded | Account cabinet, API token, confirmation of current contract |
| DonationAlerts | OAuth donation history with persisted token rotation; skips marked tests and non-donation alerts | OAuth application and owner authorization |
| XMR | Deferred to a dedicated watch-only qualification | Owner approval for view key custody and VPS resources |

BTC uses block time for mined transactions.
Treat on-chain transfers as incoming funds rather than verified donations.
Configured chain finality reduces reorg risk. A deep reorg cannot currently
retract a notification already sent or automatically reconcile a historical
row that disappears from an API.

## Provider setup

- **DonatePay.ru**: sign in to [the API page](https://donatepay.ru/page/api),
  obtain the token for the account on the site and put it in the service
  environment as `DONATEPAY_TOKEN`. Enable the source. The public
  `/api/v1/transactions` and `/api/v1/user` paths returned an authentication
  error as expected. The authenticated response shape and ID pagination were
  implemented against the [published third-party client](https://github.com/Naglfario/DonatePay).
  Check them against the provider cabinet and an authenticated read before
  production. Set a source `asset` only after confirming the balance currency;
  leaving it unset omits the balance. Test alerts and withdrawals are ignored.
- **DonationAlerts**: register an OAuth client in the provider cabinet, follow
  [the OAuth instructions](https://www.donationalerts.com/apidoc) for the
  authorization-code grant, and request only `oauth-donation-index`. Set
  `DONATIONALERTS_CLIENT_ID` and `DONATIONALERTS_CLIENT_SECRET`. Save the initial
  `access_token` and `refresh_token` in a JSON file in the service state
  directory with mode 0600. Set `providers.donationalerts.token_file` to that
  absolute path, make its directory writable by the service account and enable
  the source. Refresh rotates the file atomically. Use a single instance per
  token pair. The read scope does not expose a settled account balance. The
  history adapter produces a confirmed receipt for accepted donation records
  and honours cancellation/refund status when the payload provides it. Verify
  actual test and refund representations before production.
  The alert category and pagination fields follow the
  [published client contract](https://github.com/StimulCross/donation-alerts/tree/main/packages/api/src/api/donations).
- **Both donation providers**: if an authenticated response uses local
  timestamps with no UTC offset, confirm the timezone in the account/API
  documentation and set the matching IANA timezone for that provider. The
  service refuses to guess it. It revisits a seven-day overlap after each
  successful poll. Older changes or reversals omitted from provider history
  require manual reconciliation.
- **Etherscan / TronGrid**: use the keys for the configured official endpoints
  and set `token_decimals: 6` for the supplied USDT and USDC contracts. Keep
  separate source IDs per network and asset. No signing key is needed.
- **Monero**: the public address cannot reveal incoming payments. A separate
  stage can qualify a view-only wallet and an authenticated loopback wallet RPC.
  Scan for the published subaddress under its owner-controlled primary wallet.
  Keep the view key confidential. View-only balances cannot reliably identify
  outputs spent elsewhere without additional key-image bookkeeping. Evaluate
  storage/CPU and restore-height requirements before adding the service.

## Read-only qualification

Run `tg-payment-monitor --config CONFIG --env ENV --check-sources` under the
service account before deployment. This prints only source IDs, statuses and
operation counts. It does not open SQLite or connect to Telegram. A rate-limited
provider starts a per-provider cooldown for the remaining sources in the same
check, so the command does not immediately repeat a burst against one API.
DonationAlerts
may refresh and persist OAuth tokens if needed. A failing source does not stop
the other checks. Confirm account identity and representative records privately
against the provider portal before enabling notifications. Do not copy tokens,
donor metadata or transaction payloads into Git or an issue tracker.

Back up SQLite before the upgrade. A source without a checkpoint establishes
its baseline silently, including funds awaiting the configured depth. On
subsequent polls, the cursor advances in the same SQLite transaction as the
operations and notification queue. The maximum page count bounds each scan.
When the provider cannot cover the scan within that limit, the source reports
an error and keeps its previous checkpoint and balance.

The first re-scan with the new chain cursors may read more history than a
normal poll. It suppresses alerts for receipts dated at or before the previous
timestamp checkpoint. A legacy TRC-20 transaction without an event index is matched to
one re-observed event with the same amount to avoid duplicating that row.
Review a backup for previously mislabelled token rows or ambiguous old events.
Past rows imported from the original schema may only have discovery time.
`/today` and `/month` use the stored occurrence time in UTC and show gross
amounts grouped by currency. A provider refund or cancellation received later
removes the original receipt from those totals.
