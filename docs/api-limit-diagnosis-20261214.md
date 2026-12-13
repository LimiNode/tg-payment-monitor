# Etherscan / TronGrid: bounded diagnosis, 14 December 2026

Runtime under review: `50ac49023f0af6d5a9d6295b0f92c62609b9300d`.
The VPS used its identical code candidate `e0fa9a60a35b66296dfc7e59dc8f6e3eaae3ea8c`.
No installed package, configuration, credential, service or accepted source file
was changed. Only this diagnostic report and the first-start procedure are added.

## Method and safety boundary

The service remained disabled/inactive. Probes ran as `tg-payment-liminode`,
with the existing config and candidate `src` on `PYTHONPATH`, without SQLite,
Telegram or payments. HTTP logging was disabled. The diagnostic hooks output
only an allowlisted method name, ordinal, HTTP/application status, recognized
error categories, timing and numeric limits. Keys, authorization headers,
credential-bearing URLs, raw response bodies and balances were not printed.

The bounded sequence was:

1. One native balance request per provider, to distinguish a first-request
   rejection from a burst within a scan. Both returned HTTP 200.
2. One native scan per provider at the accepted pacing, capped at eight HTTP
   requests per scan. Each stopped on the fourth request's rate-limit error.
3. After the provider window, one comparison scan per provider, capped at eight
   requests, at 600ms (Etherscan) / 1100ms (TronGrid). These values were changed
   in the short-lived diagnostic Python process only. Both scans succeeded.
4. After the window, one TronGrid scan at the accepted 100ms pacing, capped at
   eight requests, to resolve the exact failing route. It reproduced the fourth
   request failure. No automated retry loop was used.

Total: 23 actual HTTP requests, including the initial isolated balances; no
automatic retries. Every probe was read-only. No owner credentials were requested.

## Observed results

### Etherscan

| Request | Method | Accepted 360ms pacing | 600ms comparison |
| --- | --- | --- | --- |
| 1 | `account.balance` | HTTP 200, application status 1 | success |
| 2 | `proxy.eth_blockNumber` | HTTP 200, valid response | success |
| 3 | `account.txlist` | HTTP 200, no transactions | success |
| 4 | `account.txlistinternal` | HTTP 200, application status 0, rate-limit category; message specifies 3/sec | success, no transactions |

Observed request-start gaps at the accepted setting: 398/361/362ms.
The 600ms comparison had gaps 601/601/602ms and completed with zero operations.
Neither run exposed a `Retry-After` header. HTTP 200 alone is not proof of API
success: the fourth accepted-setting response is an application-level refusal.

This establishes short-window throttling during a multi-method scan, not a
failure of the first balance request. It does not establish a special tariff
restriction for `txlistinternal`, account-wide competing traffic, or the exact
provider-side accounting window. The same method works in the slower control.

### TronGrid

| Request | Method | Accepted 100ms pacing | 1100ms comparison |
| --- | --- | --- | --- |
| 1 | `GET /v1/accounts/{address}` | HTTP 200 | success |
| 2 | `GET /wallet/getnowblock` | HTTP 200 | success |
| 3 | `GET /walletsolidity/getnowblock` | HTTP 200 | success |
| 4 | `GET /v1/accounts/{address}/transactions` | HTTP 429; frequency limit 500; suspended for 30 seconds | success |
| 5 | `GET /v1/accounts/{address}/internal-transactions` | not attempted after refusal | success |

The original trace had request-start gaps 123/102/101ms. The slower control
had gaps 1103/1102/1102/1102ms and completed with zero operations. A separate
bounded default-pacing trace confirmed the failing fourth route and 30-second
suspension. No `Retry-After` header was present.

## Provider rules and account-specific limits

Checked the official documentation on 14 December 2026:

- [Etherscan rate limits](https://docs.etherscan.io/resources/rate-limits):
  Free is documented as 3 calls/sec and 100,000 calls/day on supported chains.
  The page also documents daily-limit blocking and paid-plan overage. No
  billing/overage setting was changed.
- [Etherscan error categories](https://docs.etherscan.io/resources/common-error-messages)
  distinguish application rate limits, invalid keys and unsupported methods.
  [The internal-history method](https://docs.etherscan.io/api-reference/endpoint/txlistinternal)
  is documented. The live successful control disproves a blanket inability of
  these credentials to read it at the time of this test.
- [TronGrid rate limits](https://developers.tron.network/reference/rate-limits):
  quotas are in **Credits**, with endpoint-specific costs. Keys on one account
  share per-second and daily allowances; daily allowance resets at 00:00 UTC.
  The documented examples include 80 Credits for `getnowblock` and 200 Credits
  for TRC-20 transfer history. A fixed requests-per-second number is therefore
  insufficient to calculate headroom. The observed value 500 is from this
  key's rejection; the account dashboard remains the source for its full plan.

Owner-authenticated dashboards were not accessed in this pass. The actual plan
names, remaining daily allowance and other consumers of either account are
**not verified**. Successful first requests and slower complete scans do not
support a claim that the daily quota was exhausted during these probes.

## Recommendations and current hold

1. Before buying a plan or rotating keys, inspect per-second/daily usage and
   other applications using the same account/key in both dashboards. No
   credential reconfiguration is indicated by the observed results.
2. A small follow-up may set a conservative shared pacing floor, using the
   successful 600ms / 1100ms controls as starting evidence. It must qualify all
   eight sources at the **actual final setting**, including token and paginated
   history requests. These comparisons do not qualify ERC-20 or TRC-20, do not
   alter the accepted constants, and do not guarantee future availability.
3. For TronGrid, calculate Credits from the actual endpoints and account
   budget before increasing load. An account-wide shared limit matters more
   than creating another key on the same account. Request a higher allowance
   only if verified usage cannot fit the existing one.
4. Preserve provider cooldown. Honour `Retry-After` when supplied; in these
   probes it was absent. The accepted 120s cooldown exceeds the observed
   30-second TronGrid suspension. Do not repeatedly invoke CLI checks during
   a temporary block or exhausted daily allowance.
5. Either wait for final eight-source qualification or obtain explicit owner
   approval for the confirmed-source-only start described in
   [first-start procedure](first-start-procedure.ru.md).

Code acceptance remains valid. Operational qualification remains PARTIAL and
first start remains HOLD: the slower settings existed only inside diagnostics.
The production SQLite file and all eight baseline checkpoints remain absent.
