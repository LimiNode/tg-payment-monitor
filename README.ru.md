# tg-payment-monitor

Самостоятельный read-only Telegram-монитор для криптовалютных кошельков и
платёжных источников. Бот не содержит seed-фраз, приватных ключей, функций
вывода средств или подписи транзакций.

Первая версия поддерживает polling-адаптеры Bitcoin через mempool.space,
Ethereum через Etherscan API и TRON/TRC-20 через TronGrid. Monero view-only,
DonationAlerts, DonateX, Patreon и realtime/webhook-провайдеры находятся в
roadmap и не выдаются за реализованные интеграции.
