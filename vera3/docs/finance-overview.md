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

## Automatic Mono evidence capture

The existing successful Mono import tick calls the evidence capture inside its cache
transaction. Set `VERA_FINANCE_MONO_ENRICHMENT=1` in the dashboard environment to
opt in; default off. The first successful **recent** self-owned poll sets a start
timestamp per account, so old fetched pages are not bulk-enriched. The worker
stores normalized facts and a revision on the existing cached operation; replay with
unchanged evidence keeps that revision and never creates a journal record. A bank
correction against the same native ID marks review conflict and leaves the ledger
untouched. An existing journal row supersedes the statement display only on exactly
one identical proof link and matching financial facts. Nothing here submits orders,
transfers funds, or changes any manually confirmed ledger row.

Mono's normalized statement payload proves a signed movement in the registered
account currency, not the purchaser/payer or bookkeeping category. Transfer hints
do not prove the other leg. Holds remain unresolved; this adapter has no
authoritative reversal/cancellation link. A missing payer/category/counterpart
remains in review. Mono cannot use email notification fingerprints as statement IDs.
BIDV/Gmail and Bybit Card candidates are unchanged: no automatic ledger posting
without a verified, cross-source native movement link and confirmed interpretation.
