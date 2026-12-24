# Finance: source evidence, history, and safe automation

The owner-only overview reads the Vera ledger, balance anchors, approved Mono archives and the
currently scoped Bybit card cache. It does not contact the banks or update their data.
BIDV does not have a verified direct statement adapter in this window. Data already
posted to the ledger remain in history, including manually recorded accounts and cash.
A missing direct feed or unverified period is never treated as having no transactions.
Mono's archive and Bybit candidates are flagged separately from postings. Mono can
link to an existing ledger row only on verified provider/account/movement proof plus
matching transaction facts. Amount alone never links. The other authorized Mono
profile is shown in history but stays outside the personal chart. Use the older-history
button for subsequent 500-record keyset pages; losing an old page on live refresh
does not remove data. Partial extracts and exceptions remain in the review UI.

Chart totals are produced on the server per currency. Account series stop after the
latest anchor or confirmed ledger movement; unanchored and estimated balances cannot
produce a certified total. The date of the balance and the latest successful source
contact are separate fields. A balance shown as recorded is not independent evidence
that all preceding bank movements arrived.

## Balance lines

## Section layout

Three tabs: «Обзор», «Календарь», «На разбор». «Обзор» shows the balance chart, then the
current balance per currency and every account with its balance date, source, last update
and error, with the Mono and Bybit connection and setup panels beneath; then the transaction
history with search, account / direction / status filters and editing. When the bank feed
(F6) is enabled, the history has a «Лента банка» switch with its filters and explanations;
owner questions live in «На разбор». The former «Транзакции» and «Источники» tabs are gone;
`#finance:feed`, `#finance:transactions`, `#finance:sources` and `#finance:history` open the
matching place of «Обзор», `#finance:calendar` and `#finance:unresolved` their tabs.
The calendar was empty because it only read planned payments and income from the manual
ledger; it now also marks each day's confirmed income and expense (`days`).

The «Обзор» tab opens with the balance chart: one chart per currency, switched in place
(amounts in different currencies are never added; no exchange rates are applied). `lines`
in `balances.py` turns the existing daily series of one currency into runs of known values:
one thin line per own account, plus the personal total as a separate, thicker line.
Missing days break the line and are never interpolated; an estimated stretch is a separate
dashed run, and the total has no value where any included account is unknown or estimated.
An account the owner excluded from the total keeps its (dashed) line but is marked
`in_total: false`. Accounts of the other Mono profile and ledger rows with another owner
or payer never reach the chart. `overview.read` attaches `lines` to each currency group;
it reads stored balances only and writes or syncs nothing.

The browser view (`finance-lines.js`) draws SVG lines on a shared date axis with a
tap/hover crosshair: the tooltip lists the date and every visible line's value. The
legend doubles as labels (colour + shape per account, current value) and toggles lines;
the y-scale follows the visible lines.
A day picked by click, tap, drag or keys is kept per currency (ISO date) across data
refreshes and history filter redraws; if it leaves the range, the chart falls back to the
latest day with a value. The total is per currency, not an FX-converted sum of all accounts.
The categorical palette was checked with the dataviz validator against the console panes in light and dark mode.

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
- `nightly_tick` is called by the dashboard worker independently of Studio schedule activation.
  `nightly_refresh` persists one derived calendar snapshot per ICT day from 02:00 onwards.
  A rollout after 02:00 is eligible on its first healthy worker tick; someone does not have to
  wait until the next day. Confirm the matching `nightly_as_of_day` in the owner calendar rather
  than inferring execution from the deployment or from the live forecast.
- `lines` builds the per-account and total runs for the balance chart; `_runs` splits a
  series at every missing day and at estimate boundaries.
- `collect` gathers every overview operation, account connection and balance chart without
  paging; `overview.read` cuts it into 500-record keyset pages. Each connection carries
  `error`: a failed Mono read (`retry`) or a Bybit sync with errors, shown at the account.
- `movement_days` (calendar) sums, per day and currency, confirmed personal ledger movements
  and own bank-statement lines of the month. Proposals, holds, possible transfers, Poster
  reference rows and other owners' accounts stay out; `get_calendar` returns them as `days`
  (or `null` when the overview cannot be read) next to the ledger forecast.
- `posted_operations` materializes settled ledger movements for the overview. `statement_key`
  provides a stable opaque identity for an account-scoped provider transaction.
  `matches_statement` requires confirmed account, provider proof and matching facts before
  treating a statement line and an existing ledger entry as one operation.
