# Подготовка общего кандидата PR #1 и #2

Актуальные результаты corrective pass и ограничения запуска:
[квалификация от 14 декабря 2026 года](qualification-20261214.md).

Следующий этап: [диагностика ограничений API](api-limit-diagnosis-20261214.md) и
[процедура интеграции и первого запуска A/B](first-start-procedure.ru.md).

Кандидат PR #2 включает исправления PR #1. Проверять, собирать и развёртывать
нужно итоговую ветку `feat/active-support-sources-20261212`. Промежуточный
PR #1 отдельно не развёртывается. После приёмки PR #1 перенести базу PR #2
на актуальный main и повторить проверки общего дерева.

## Учётные данные

Секреты вводятся в защищённом SSH-сеансе владельца. Не вставляйте их в чат,
комментарии GitHub, аргументы команд или исходники. На VPS используйте отдельного
пользователя `tg-payment-liminode`, каталог конфигурации
`/etc/tg-payment-monitor/liminode` и каталог состояния
`/var/lib/tg-payment-monitor/liminode`. Каталоги доступны только root и
пользователю сервиса. Файл окружения и файл OAuth-токенов должны иметь права 0600.
Шаблон окружения находится в `examples/.env.example`.

### Команды на подготовленном VPS

Подключитесь в интерактивном PowerShell-сеансе:

```powershell
ssh -i "$env:USERPROFILE\.ssh\liminode_core_02" root@liminode.duckdns.org
```

Для ввода каждого ключа запустите соответствующий помощник. Он читает секреты
скрыто и сохраняет их в .env с правами 0600:

```sh
liminode-treasury-setup telegram
liminode-treasury-setup etherscan
liminode-treasury-setup trongrid
liminode-treasury-setup donatepay
liminode-treasury-setup donationalerts
```

Источники можно настраивать постепенно. Telegram-помощник проверяет имя бота
через getMe и предлагает отправить одноразовую команду в его личный диалог.
По ней он получает ID владельца без сторонних Telegram-ботов и без вывода
истории сообщений. Секреты и содержимое ответов API в вывод не попадают.
Для DonationAlerts зарегистрируйте redirect URI, принятый кабинетом, и
передайте его помощнику. Для loopback URI браузер может показать ошибку
соединения после авторизации: скопируйте полный конечный URL из адресной строки
в скрытый запрос помощника. State и точный callback проверяются до обмена code.
Публичный веб-сервер для OAuth не устанавливается.

Помощник включает соответствующий источник в YAML после сохранения ключа.
Сервис остаётся выключенным. При offset-less датах DonatePay/DonationAlerts
потребуется указать подтверждённую timezone через редактор config.yaml.

После каждого подключённого источника можно выполнить:

```sh
sudo -u tg-payment-liminode /opt/tg-payment-monitor/.venv/bin/tg-payment-monitor --config /etc/tg-payment-monitor/liminode/config.yaml --env /etc/tg-payment-monitor/liminode/.env --check-config
sudo -u tg-payment-liminode /opt/tg-payment-monitor/.venv/bin/tg-payment-monitor --config /etc/tg-payment-monitor/liminode/config.yaml --env /etc/tg-payment-monitor/liminode/.env --check-sources
```

Начальный YAML включает BTC. Аутентифицированные источники ожидают своих
ключей. Для подготовленного экземпляра выбраны 120 секунд между опросами и
порог 3 блока для BTC, 12 для Ethereum, 20 для TRON с проверкой solidified
истории. Эти параметры можно согласовать перед запуском. Код и зависимости
устанавливаются из точного коммита, а версия зависимостей сохраняется в
`/opt/tg-payment-monitor/installed-requirements.txt`.

1. **Telegram.** В официальном @BotFather создайте отдельного бота командой
   `/newbot`. В защищённом редакторе окружения задайте `TELEGRAM_BOT_TOKEN`.
   Отправьте этому боту `/start` из личного аккаунта. Пока монитор не запущен,
   получите собственный числовой user/chat ID из `getUpdates` этого бота через
   локальный API-клиент, который читает токен из окружения и не журналирует URL.
   В личном диалоге эти два ID совпадают. Укажите это положительное число в
   `TELEGRAM_ADMIN_CHAT_ID` и `TELEGRAM_ADMIN_USER_IDS`.
   Команды и уведомления разрешены только этому приватному чату.
2. **Etherscan.** Войдите в [кабинет API](https://etherscan.io/myapikey),
   создайте ключ для Ethereum mainnet и задайте `ETHEREUM_API_KEY` в окружении.
   В YAML оставьте официальный v2 endpoint, chain ID 1, нужные публичные адреса
   и точные контракты USDT/USDC из примера. Для обоих токенов decimals равно 6.
   Доступность методов и лимиты выбранного тарифа проверяются через
   `--check-sources`; при ограничении API источник останется недоступным.
3. **TronGrid.** Зарегистрируйтесь в [TronGrid](https://www.trongrid.io/),
   создайте API key для mainnet и задайте `TRON_API_KEY`. Укажите обычный
   опубликованный TRON-адрес для TRX и USDT. Контракт USDT и decimals 6 приведены
   в YAML. Секреты кошелька и права подписи не нужны.
4. **DonatePay.ru.** Откройте [раздел API](https://donatepay.ru/page/api)
   своего аккаунта. Сверьте методы чтения `GET /api/v1/user`,
   `GET /api/v1/transactions`, формат статусов и пагинацию `before` с
   документацией кабинета. Создайте ключ с минимальными доступными правами
   и задайте `DONATEPAY_TOKEN`. Если сервис не предлагает отдельные read-only
   права, учтите фактические возможности ключа при выборе аккаунта.
   В YAML включите источник. Валюту баланса и timezone указывайте только после
   сверки с кабинетом и реальным ответом. Без заданной валюты баланс пропускается,
   а валюта каждой операции берётся из самой операции.
5. **DonationAlerts.** В кабинете зарегистрируйте OAuth-приложение с точным
   redirect URI, которым вы управляете. Задайте client ID и secret в окружении.
   Откройте адрес `https://www.donationalerts.com/oauth/authorize` с параметрами
   `client_id`, `redirect_uri`, `response_type=code`,
   `scope=oauth-donation-index` и случайным `state`. Сверьте возвращённый state.
   Обменяйте одноразовый code через `POST /oauth/token` с grant_type
   `authorization_code`, client ID/secret и тем же redirect URI, используя
   локальный OAuth-клиент без журналирования токенов. Сохраните access_token и
   refresh_token в
   `/var/lib/tg-payment-monitor/liminode/donationalerts-tokens.json` в формате
   `{"access_token":"…","refresh_token":"…"}`, владелец — пользователь сервиса.
   Укажите абсолютный token_file в YAML и включите источник. Проверьте timezone,
   категорию Donations, text/audio, представления тестов и возвратов по
   [документации](https://www.donationalerts.com/apidoc) и кабинету.
   Автоматическое продление токена уже реализовано.

Пример настройки прав для существующих файлов, после создания пользователя:

```sh
sudo chown -R tg-payment-liminode:tg-payment-liminode /etc/tg-payment-monitor/liminode /var/lib/tg-payment-monitor/liminode
sudo chmod 700 /etc/tg-payment-monitor/liminode /var/lib/tg-payment-monitor/liminode
sudo chmod 600 /etc/tg-payment-monitor/liminode/.env
sudo chmod 600 /var/lib/tg-payment-monitor/liminode/donationalerts-tokens.json
```

Файл токенов создаётся только для включённого DonationAlerts. Для настройки
секретов используйте редактор без общедоступных swap/backup-файлов. Установку
кода и разрешения systemd описывает [deployment.md](deployment.md).

## Квалификация перед запуском

Из checkout общего кандидата выполните:

```sh
python -m pytest -q
python -m compileall -q src tests
tg-payment-monitor --config CONFIG --env ENV --check-config
tg-payment-monitor --config CONFIG --env ENV --check-sources
```

`--check-sources` не открывает SQLite и не отправляет Telegram-сообщения.
Для DonationAlerts он может обновить файл OAuth-токенов. Сверьте несколько
реальных операций и баланс с кабинетами приватно, включая время, валюту,
поступление/вывод, тест и доступный пример возврата. Если соответствующего
примера нет, отметьте его как непроверенный. По каждому источнику зафиксируйте
только результат, дату и ограничение, без токенов и персональных данных.

Локальные mock-тесты проверяют начальную синхронизацию, повторный запуск с
той же SQLite, миграцию старой схемы, восстановление очереди, возвраты,
авторизацию и приватный чат. Производственный запуск допускается после
приёмки владельцем. При первом запуске используйте `sync.initial_mode: resume`
или `baseline`; `backfill` разрешает уведомления о старой истории.

После запуска сначала проверьте `/ping` и `/health`: первая команда не обращается
к платёжным API, а вторая показывает SQLite, heartbeat цикла, доступные и
ограниченные источники и очереди уведомлений. Затем проверьте `/status`,
`/balance`, `/today` и `/month` в личном
диалоге. При неопределённой доставке `/uncertain [PAGE]` показывает пять
операций на страницу и полные команды восстановления. Сначала сверьте
Telegram-историю: повторная отправка может создать дубль. `/recover KEY`
ставит уведомление в очередь только при фактическом переходе из uncertain в
pending. Отменённые и возвращённые операции восстановлению не подлежат.

## Подтверждённое и ожидающее проверки

- Локальные fixtures подтверждают учёт, очередь и адаптеры.
- Публичный BTC-адрес был успешно прочитан через Esplora без новых уведомлений.
- Форматы части TronGrid API сверены с публичными ответами. Полный опрос
  без ключа встретил 429.
- Полные read-only проверки Etherscan, TronGrid, DonatePay и DonationAlerts
  ожидают настройки учётных данных владельцем.
- XMR остаётся отдельной квалификацией watch-only кошелька, хранения view key,
  поддержки subaddress и доступных ресурсов VPS.

## Снимок настройки владельца · 13.12.2026

На LimiNode Core 01 настроены отдельный Telegram-бот, Etherscan, TronGrid,
DonatePay и DonationAlerts. Токены и ключи в репозитории и журнале не
сохраняются. Systemd-экземпляр остаётся `disabled/inactive`, уведомления
не отправлялись.

Последний read-only запуск `--check-sources` дал следующие результаты:

| Источник | Результат |
| --- | --- |
| BTC | read succeeded, 0 новых операций |
| Ethereum native | rate limited |
| USDT ERC-20 | read succeeded, 0 новых операций |
| USDC ERC-20 | read succeeded, 0 новых операций |
| TRX | rate limited |
| USDT TRC-20 | rate limited |
| DonatePay | read succeeded, 0 новых операций |
| DonationAlerts | read succeeded, 0 новых операций |

Rate limit означает ограничение запроса провайдером в момент проверки. Это не
подтверждает наличие или отсутствие новых поступлений. Перед включением
службы повторить проверку после окна ограничения, затем сверить представительные
операции с кабинетами Etherscan, TronGrid, DonatePay и DonationAlerts.
