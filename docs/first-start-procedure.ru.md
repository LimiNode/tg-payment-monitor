# Treasury: интеграция и первый запуск

Обновлено 14 декабря 2026 года для итогового RPC-кандидата. Владелец разрешил
интеграцию PR #1 → #2 → #3, установку и контролируемый запуск варианта A после
успешной квалификации установленного пакета. Автозапуск, публичный release и
окончательная эксплуатационная приёмка остаются за отдельным разрешением.

Фактический результат установки и перезапуска:
[отчёт контролируемого запуска](controlled-start-20261214.ru.md).

## Зафиксированное состояние

- PR #1: `8b7194c50b3e2249121193d22c8ab779562c2bc4`, база `main`.
- PR #2: `b6c16d6f1c12c717f73aa7c4b3a90b11abbc3c6b`, база — ветка PR #1.
- Принятый RPC runtime PR #3: `00ca3c0e7eab0ac0450f25dd87926381773b311e`.
- Принятое дерево `src`: `673e8c186619863f9e77e784bf99ba6727c1b0e4`;
  дерево `tests`: `23f5128588698f6770322c59bde20c9a318dd960`.
  Добавленные после приёмки отчёты не должны менять эти деревья без нового ревью.
- На VPS принятому коду идентичен отдельный кандидат
  `/opt/tg-payment-monitor/candidates/86643eb6f47a515f38ab3d83295a869d8b1a410f`.
  Это **не установленный пакет**: сервис использует прежний virtualenv и код.
- Treasury `disabled/inactive`, SQLite ещё нет, baseline 0/8. Credentials
  настроены; повторно вводить их или проходить OAuth не требуется.

## Выбор варианта запуска

### A — все восемь источников

Получить успешную квалификацию BTC, ETH, USDT ERC-20, USDC ERC-20, TRX,
USDT TRC-20, DonatePay и DonationAlerts на окончательных настройках. Отдельно
сверить реальные доступные примеры операций и ограничения истории с кабинетами.
Не засчитывать пропущенный из-за cooldown источник как PASS.

В RPC-кандидате проверены 8/8 источников истории и 5/5 RPC-балансов.
См. [результаты квалификации](rpc-balances.ru.md). До первого старта повторить
один ограниченный check-sources с установленным пакетом и рабочим YAML.
Ethereum RPC: `https://ethereum-rpc.publicnode.com`; TRON Solidity:
`https://tron-solidity-rpc.publicnode.com`. Для выбранного TRON endpoint genesis
побайтно совпал с ответом официального mainnet `api.trongrid.io`:
`00000000000000001ebf88508a03865c71d452e25f4d51194196a1d22b6653dc`.

### B — только подтверждённые источники

Предложенный минимальный набор — BTC, DonatePay и DonationAlerts. Для ETH,
USDT/USDC ERC-20, TRX и USDT TRC-20 требуется явное согласование временного
исключения владельцем. До такого решения YAML не меняется.

После разрешения отключить только соответствующие записи через `enabled: false`,
сохраняя ID, адреса, ключи и контракты. Зафиксировать дату исключения и перечень
источников. Не создавать нулевые балансы или искусственные checkpoint.
Перед поздним подключением сверить поступления за весь исключённый период и
явно принять, какая история входит в тихий baseline. Первый успех после простоя
не отправит автоматические уведомления о старых поступлениях. Проверить запись
импорта baseline в журнале; не выдавать её за отсутствие поступлений.

## Интеграция PR #1 → #2 → #3

1. Повторно получить фактические HEAD всех трёх PR и `main`, проверить ancestry
   PR #1 → PR #2 → PR #3 и применимые локальные/hosted проверки точного кандидата.
   Если после этой инструкции менялся код, остановиться для нового ревью.
2. Интегрировать PR #1 штатным merge с проверкой его HEAD, без `--admin` и
   обхода правил защиты. Не устанавливать промежуточный PR #1 на VPS.
3. Перенести базу PR #2 на `main`. Rebase ради этой операции не требуется:
   принятый commit PR #1 уже входит в новый main. Повторно проверить diff и
   отсутствие посторонних изменений. При конфликте сверить итоговые деревья.
4. Снять Draft и интегрировать PR #2 с проверкой его HEAD. Затем перенести базу
   PR #3 на main, проверить diff, снять Draft и интегрировать с проверкой HEAD.
   Проверить ancestry всех трёх принятых HEAD и итоговый `src`/`tests` tree.
   Выполнить pytest, compileall и проверку конфигурации итогового дерева.
5. Зафиксировать source commit после интеграции и SHA256 нового исходного
   архива. Не устанавливать старый ZIP, старый dist или один только PR #1.

Команды просмотра, не изменяющие GitHub:

```sh
gh pr view 1 --repo LimiNode/tg-payment-monitor --json headRefOid,baseRefName,state
gh pr view 2 --repo LimiNode/tg-payment-monitor --json headRefOid,baseRefName,state
gh pr view 3 --repo LimiNode/tg-payment-monitor --json headRefOid,baseRefName,state
git fetch origin
git merge-base --is-ancestor 8b7194c50b3e2249121193d22c8ab779562c2bc4 origin/feat/active-support-sources-20261212
git rev-parse origin/feat/rpc-balances-20261214:src origin/feat/rpc-balances-20261214:tests
```

## Установка точного кандидата после разрешения

1. Проверить `inactive/disabled`, отсутствие другого экземпляра и свободное
   место. Сохранить прежние исходники, собранный wheel установленной версии,
   snapshot зависимостей и systemd unit для отката.
2. Сохранить config, `.env` и OAuth-файл только на VPS в root-only резервной
   копии с правами 0600/0700. Если SQLite уже появилась, резервировать её
   консистентно при остановленном сервисе. Не создавать пустую БД ради проверки.
3. Распаковать новый архив в отдельный каталог, проверить SHA256 архива и
   файлы относительно зафиксированного source commit. Запустить тесты кандидата
   от пользователя сервиса до установки.
4. Собрать wheel именно из этого каталога с изолированными build dependencies,
   затем установить локальный wheel в используемый unit виртуальный Python,
   сохранив квалифицированные runtime-зависимости:
   `python -m pip wheel --no-deps --wheel-dir /path/to/wheels /path/to/verified/source`,
   затем `/opt/tg-payment-monitor/.venv/bin/python -m pip install --no-index --no-deps --force-reinstall /path/to/wheels/tg_payment_monitor-0.1.0-py3-none-any.whl`.
   Не предполагать наличие setuptools в production virtualenv: он нужен для
   сборки, а не для работы бота. Сверить установленные `.py` с исходниками.
   Не заменять credentials, SQLite, OAuth-файл или ID источников.
5. Проверить `tg_payment_monitor.__file__` через Python **без PYTHONPATH**,
   сравнить установленные `.py` с принятым `src`, выполнить `pip check` и
   `--check-config`. Сохранить точный source marker через запись с настоящим
   переводом строки и новый snapshot зависимостей.
6. Выполнить один read-only `--check-sources` с установленным пакетом и выбранным
   набором источников, без PYTHONPATH на отдельно размещённый кандидат.
   Если квалификация неполная — не переходить к запуску варианта A.
   В рабочем YAML явно включить оба согласованных `balance_rpc_url`, сохранив
   credentials, адреса, wallet ID и OAuth-файл. Проверка должна дать 8/8 истории
   и 5/5 RPC-балансов; read-only проверка сама baseline не создаёт.

## Контролируемый первый запуск

После согласования варианта A/B выполнить `systemctl start`, **не enable**.
Убедиться, что существует только один процесс и systemd не перезапускает его.
Проверить `/ping`, `/health`, `/status` и `/balance` в личном чате владельца.
Наблюдать первый полный poll и запись тихого baseline каждого включённого
источника. Сверить imported history, состояние очереди, `uncertain` и балансы.
Не использовать `backfill` и `/recover` для проверки связи.

```sh
sudo systemctl start tg-payment-monitor@liminode.service
sudo systemctl status --no-pager tg-payment-monitor@liminode.service
sudo systemctl show tg-payment-monitor@liminode.service -p ActiveState -p UnitFileState -p NRestarts
sudo journalctl -u tg-payment-monitor@liminode.service --since '15 minutes ago' --no-pager
sudo systemctl stop tg-payment-monitor@liminode.service
sudo systemctl restart tg-payment-monitor@liminode.service
```

Команды остановки и перезапуска приведены для диагностики, а не для выполнения
всего блока подряд. Контролируемо перезапустить только после первого baseline;
проверить сохранность checkpoint, OAuth и отсутствие повторных уведомлений.
Реальную доставку уведомлений проверять отдельно согласованным сценарием, не
создавая платёж без разрешения. Включение автозапуска — после итоговой приёмки.

При ошибке остановить только Treasury. Не удалять SQLite и не восстанавливать
старую БД поверх новой без сверки доставленных уведомлений: это может создать
дубли. Contact Relay, Umami и Nginx для запуска Treasury менять не требуется.
