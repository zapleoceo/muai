# Finance: source evidence, history, and safe automation

The owner-only overview reads the Vera ledger, balance anchors, approved Mono archives and the
currently scoped Bybit card cache. It does not contact the banks or update their data.
BIDV does not have a verified direct statement adapter in this window. Data already
posted to the ledger remain in history, including manually recorded accounts and cash.
A missing direct feed or unverified period is never treated as having no transactions.
Mono's archive and Bybit candidates are flagged separately from postings. Mono can
link to an existing ledger row only on verified provider/account/movement proof plus
matching transaction facts. Amount alone never links. An authorized Mono
connection that is not marked as the owner's money is shown in history but stays outside the personal chart. Use the older-history
button for subsequent 500-record keyset pages; losing an old page on live refresh
does not remove data. Partial extracts and exceptions remain in the review UI.

Chart totals are produced on the server per currency. Account series stop after the
latest anchor or confirmed ledger movement; unanchored and estimated balances cannot
produce a certified total. The date of the balance and the latest successful source
contact are separate fields. A balance shown as recorded is not independent evidence
that all preceding bank movements arrived.

## Transfers between own cards

`own_transfers.fold` turns two statement rows into one `transfer` row (`account` → `target`, status `own_transfer`), so
the history counts neither an expense nor an income. Each side is a `Leg`. The rule is the one the Financier uses,
`explain_rules.own_transfer_pairs`: opposite sums in one currency on two own accounts, the only match within two hours, no more
than five minutes apart, and no other purpose named by the bank. Only a direct «no» of the owner
keeps the pair as two operations (`own_transfer.refused`, the latest clear word wins): he refused the pair, undid the record of the
code, or gave both sides a ready answer (`explain_rules.PRESETS`) other than a transfer (`own_transfer.answered`). His own words are not
interpreted: with an unclear or contradictory answer, or with one side unanswered, the pair stays a transfer and the totals do not
change. Answers written by a rule or by the code do not count (`repo.owner_answers`). Held operations are not folded. Nothing is written.

## Balance lines

The «Баланс» tab opens with absolute USD totals from the existing `balances.usd.totals` and `carried` flags (`finance-total-summary.js`); no browser-side recalculation or interpolation. «Изменение валют, %» enables the previous percent comparison (`finance-totals.js`), using each currency’s first non-zero balance of the period. Amounts are never added across currencies except the server’s USD total. The separate «Источники» tab contains account balances, source freshness and connection controls. `lines` in `balances.py`
turns the existing daily series of one currency into runs of known values:
one thin line per own account, plus the personal total as a separate, thicker line.
Missing days break the line and are never interpolated; an estimated stretch is a separate
dashed run, and the total has no value where any included account is unknown or estimated.
An account the owner excluded from the total keeps its (dashed) line but is marked
`in_total: false`. Accounts of a Mono connection that is not the owner's and ledger rows with another owner
or payer never reach the chart. `overview.read` attaches `lines` to each currency group;
it reads stored balances only and writes or syncs nothing.

The per-account charts (`finance-lines.js`) are open by default when at least two balance days are available, one currency at a time; «По счетам» collapses or opens them. They follow
the same period (`finance-period.js`). The axis covers only days that have balances. Both charts share
`finance-chart-kit.js`: ticks, marks, clipping of runs and the crosshair values. The tooltip lists the date
and every visible line's value. Legends toggle lines and the y-scale follows the visible ones. Money axis labels adapt their compact precision to the tick step, and the label column expands while dates stay aligned with the plot.
A day picked by click, tap, drag or keys is kept as an ISO date across data refreshes and history
filter redraws; if it leaves the range, the chart falls back to the latest day with a value. Mouse hover
on the combined chart only previews a day.
Currency colours are `--s2`, `--s1`, `--s3`, `--s4` in this fixed order: neighbours pass the dataviz
validator in both themes (CVD ΔE 22.6 light, 26.2 dark). `--s1` and `--s4` are close under deuteranopia,
so shapes, labels at line ends and the legend carry identity too. The four dark tokens are slightly
brighter than the validator's lightness band and keep a contrast above 3:1.

## Conditions before automatic posting

Use the existing authorized, scoped source workers for ingestion. Persist an immutable,
provider-qualified movement ID with account scope, event time, currency, exact signed
amount, settlement status, and evidence reference. Reject unsigned or incomplete
events, holds, reversals without a verified parent, unknown account ownership, and
ambiguous duplicates. A known own-account transfer requires both signed legs and must
not count as income. Reports, unverified mail, and OCR of partial statements remain in
review even when an amount is present.

The worker should use a source/account cursor and idempotency keyed on the immutable
movement ID, acquire one transactional claim, and post to the ledger only when all
conditions pass. On interruption, retry without moving the cursor past an unresolved
write. The UI retains incomplete candidates and exposes corrections in the existing
review form. Prefer audited corrections/reversals over silent rewrites; first verify
with synthetic duplicates, corrections, transfers, missing currencies, and outages.
Do not enable bulk historical imports or a writing scheduler in this UI change.

Safe first slice: `enrichment.inspect` is a dry-run decision with explicit missing fields;
it never writes, guesses a category, or starts an unattended job. Feed it persisted
structured provider facts, not arbitrary document names. A second copy of the same
file converges only if its operations have the same trusted provider/scope/movement
identifiers; when OCR or a file lacks such an ID, do not auto-apply merely because
date/amount match. Require a verified owner category mapping or leave the field unknown.

Reuse the existing authenticated source cursor and normal `finance` key/revision
guard (`st.edit` compares expected rev), `st.atomic` to serialize posting, and the
ledger proof check for cross-notification duplicates. Persist a provider-qualified
proof independently of mutable categories under that same lock; existing candidates
use `evt-<event>-<position>` or `bybit-<month><provider digest>`, Mono stores
account-qualified transaction digests. The current signed-amount/date heuristic is a
review hint only, not a replay ID. Run the replay and no-category fixtures before any
adapter or scheduler release.

## Nightly forecast

The dashboard's existing worker checks once per tick. Release compose passes
`VERA_FINANCE_CALENDAR_NIGHTLY=1` by default; explicit `0` disables it without
enabling or disabling any other schedule. Outside that compose, the code defaults
to off. The first successful tick at or after 02:00 Asia/Ho_Chi_Minh on each day
locks/reuses a single `finance_calendar_snapshot/latest` row, computed from existing
confirmed personal ledger entries. It does not update the ledger or contact a bank.
Check that `GET /console/api/finance/calendar?month=YYYY-MM` as owner returns that
ICT date as `nightly_as_of_day` after the worker's first eligible tick. The live
forecast still reads the current ledger even if nightly materialization is disabled.


## Implementation entry points

- `get_calendar` serves the authenticated owner calendar and its last successful nightly date.
  `refresh_forecast` reads the current ledger and `build_forecast` derives the requested month
  without modifying source records.
- The console calendar reads `calendar_month.get_month` instead: see [console-finance.md](console-finance.md#вкладка-календарь).
  `get_calendar` stays for the nightly snapshot check.
- `nightly_tick` is called by the dashboard worker independently of Studio schedule activation.
  `nightly_refresh` persists one derived calendar snapshot per ICT day from 02:00 onwards.
  A rollout after 02:00 is eligible on its first healthy worker tick; someone does not have to
  wait until the next day. Confirm the matching `nightly_as_of_day` in the owner calendar rather
  than inferring execution from the deployment or from the live forecast.
- `lines` builds the per-account and total runs for the balance chart; `_runs` splits a
  series at every missing day and at estimate boundaries.
- `posted` materializes settled ledger movements for the overview. `statement_key`
  provides a stable opaque identity for an account-scoped provider transaction.
  `matches_statement` requires confirmed account, provider proof and matching facts before
  treating a statement line and an existing ledger entry as one operation.


## Portfolio on the Balance tab

The current USD total and native balances stay fixed when inspecting a historical day.
Account buttons add comparison lines using the report's latest USD rates. Missing rates
disable the overlay and leave the native balance visible. Chart visibility never edits
the inclusion settings or bank data. Daily bars are changes in total balance, not a
classification of income or spending. A gap in either adjacent observation skips that bar.

### Локализованный номер платежа продавца

Точная пара подтверждённого уведомления банка и оплаченного чека сохраняет прежний
ключ: номер продавца, карта, исходная сумма, валюта и направление. Для прямого
оплаченного чека Meta с подтверждённым доменом отправителя, явными «Сведения об
оплате» и «Это не счёт на оплату» локализованный контрольный номер равнозначен
merchant reference. В официальном подтверждённом уведомлении BIDV о карточной
покупке берётся только номер из торгового дескриптора FACEBK, не код авторизации.
Неразрывные пробелы и точечная маска нормализуются, несовпадающие номера не
объединяются. Ранее записанные покупки перечитывают разрешённый первоисточник при
наличии этих меток; существующие решения о разных покупках и признаки владельца
счёта не меняются. Неподтверждённой банковской улике по-прежнему требуется доказанный
тот же счёт.

При распознавании этого формата восстанавливаются разделители между склеенными
заголовками «Это не счёт на оплату», «Сведения об оплате» и «Сумма по счёту:».
Это позволяет перечитать старый оплаченный чек с несколькими суммами и прикрепить
точное банковское подтверждение к исходному расходу без второго списания.
Проверка отправителя, уникального номера, карты, суммы и валюты остаётся обязательной.
