# Architecture

Each instance has a YAML configuration, an environment file for secrets and
an independent SQLite database. Provider adapters return a common immutable
transaction/snapshot model. Transactions retain both `occurred_at` from the
provider and `first_seen_at` from this instance. Token transfers include an
event discriminator when the provider supplies one.

The corrective beta uses bounded REST polling with pagination for Bitcoin,
Ethereum and TRON. A per-wallet SQLite checkpoint advances only after the
provider page set and all transaction records have been processed. Provider
errors are isolated per wallet; the last successful balance remains in SQLite.
The monitor does not infer income from balance deltas. `baseline` records
existing history without notification; `resume` is the normal restart mode.

Telegram commands are restricted by numeric administrator IDs. Notifications
are sent only to the configured admin chat. Definite send failures return a
transaction to `pending`; timeout-like outcomes become `uncertain` and require
explicit `/recover TX_KEY` before replay. A filesystem lock prevents two
instances from sharing one SQLite file. There is no withdrawal operation,
signing path, user account system or public HTTP endpoint.
