# Architecture

Each instance has a YAML configuration, an environment file for secrets and
an independent SQLite database. Provider adapters return a common immutable
transaction/snapshot model. The monitor stores concrete transaction IDs before
notifying Telegram, so a restart or repeated provider page does not notify the
same transaction twice.

The first beta uses bounded REST polling. Bitcoin uses mempool.space,
Ethereum uses Etherscan's account API and TRON uses TronGrid. Provider errors
are isolated per wallet; the last successful balance remains in SQLite. The
monitor does not infer income from balance deltas.

Telegram commands are restricted by numeric administrator IDs. Notifications
are sent only to the configured admin chat. There is no withdrawal operation,
signing path, user account system or public HTTP endpoint.
