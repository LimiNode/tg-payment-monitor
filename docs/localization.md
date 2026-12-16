# Owner interface and localization

The universal default is English. In the owner's private bot chat use `/language`
and select a button, or send `/language ru` or `/language en`. Regional codes such
as `ru-RU` normalize to a bundled language. A single-instance SQLite preference
survives restart. The additive `preferences` table leaves transactions, amounts,
checkpoints, balances and notification states intact; older databases are supported.

The language applies to command replies, help, financial notifications, duration
units, source-error summaries and the owner's chat-scoped Telegram command menu.
It does not change the Telegram profile, username, wallet/operation IDs, tickers,
provider names, numeric amounts or original financial timestamps. Reports continue
to use UTC. Provider failures are shown as localized categories; detailed sanitized
technical diagnostics remain in server logs. Exception class names and UTC markers
remain technical identifiers. Logs, CLI/config validation and operator documentation
remain in their existing language.

The saved language is read once during startup and cached in memory. A failed
startup read falls back to English. `/ping` never reads SQLite or provider state;
all localization lookups use the cache. Only a successful preference write updates
the cache, so a failed language change retains the current language.
A failed language write reports an error without changing the prior preference.
Menu registration is best effort; a failed registration is logged without secrets,
and startup attempts it again using the saved preference. Callback selection accepts
only the configured owner in the configured private chat, including the callback
sender check; inline/inaccessible and group messages are rejected.

`/start` and `/help` group finance, monitoring, maintenance and settings commands.
`/recover KEY` can duplicate an already-delivered notification: first inspect
Telegram history and the full key returned by `/uncertain [PAGE]`.

## Refresh behavior

`/refresh` reserves the same monitor lock used by scheduled polling **before**
awaiting Telegram progress delivery. It sends a progress message before requesting
source data, then edits that same message with full/partial/failure status, counts
and elapsed monotonic time. A concurrent request immediately reports busy without
starting another poll. Scheduled polling retains its existing skip/resume behavior.

Progress delivery is bounded to 10 seconds. Failed progress delivery does not
cancel polling; the handler attempts a final message instead. Editing the final
result is also bounded to 10 seconds. If it fails, one final send is attempted,
also bounded to 10 seconds, without repeating the poll. If that send fails, the
failure is logged; the completed monitor state and lock are unchanged.
Cancellation propagates with lock cleanup. Source errors remain isolated by the
existing monitor, and no provider pacing, cooldown, checkpoint or delivery semantics
are changed. DonationAlerts explicitly reports that its API does not provide a
balance; no zero is inferred.

## Adding a language

Copy `src/tg_payment_monitor/locales/en.yaml` to another language-code YAML file,
translate strings and the `name` label, and retain every key, placeholder, status
entry and command. Catalogs are discovered from packaged resources: no command
handler or Contact Relay dependency is needed. Keep HTML tags and escape rules;
dynamic financial/user fields are escaped by the callers. Run the tests and build
wheel/sdist to verify bundled dictionaries. Add a placeholder-parity test for the
new dictionary before shipping it.

## Deployment and acceptance

The owner UI was integrated in PR #4 and installed from source
`a0b42c1826609959f8f8fe21244a005f5170c03e` on 15 December 2026. The owner
confirmed the RU/EN Telegram interface on 17 December. A controlled restart
preserved the saved Russian preference and all 13 Russian menu descriptions;
checkpoints, balances and notification state remained intact. The universal
package default remains English for an instance without a saved preference.

The operational service is active with boot autostart disabled pending the
owner's final decision. Tag/release publication is separate from installation
and acceptance. These documentation updates do not upgrade the running package.
Automated tests use fixtures without Telegram/payment API calls or real payments.
See [controlled start](controlled-start-20261214.ru.md) and
[release preparation](releases/v0.1.0.md). Private instance checks and backup
locations are recorded in the existing liminode-ops operational report #47;
credentials, wallet values and production database contents are not packaged.
