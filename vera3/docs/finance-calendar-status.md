# Calendar refresh status

The owner calendar distinguishes the current forecast, calculated from the live journal,
from a successful materialized nightly refresh. Show the nightly marker only when
the owner calendar endpoint returns `nightly_as_of_day` for the selected month. A live
forecast with `as_of_day` alone is not evidence that the worker ran. Rendering this
status does not run a job or write any finance entries.

## Partial balance chart

The calendar keeps the complete total unknown when a selected account has
no confirmed balance or cannot be converted at a supported rate. A dotted
«Известная часть» series shows the fixed subset with balances confirmed today
and usable rates, labeled with the number of included accounts. Historical
gaps in that subset stay blank. Its forecast starts from that balance and adds the
expected movements of every included account, also those without a known balance,
because they change the same money; `partial.without_balance` counts them. Movements
without an identified account are added only when no source or account filter is set.
Movements without an exchange rate are left out. The Balance page and the journal keep their existing behavior.

## Cash flow and monthly activity

The month calendar keeps cash flow (`fact.in` and `fact.out`) separate from its
meaning. Daily and monthly `activity` use the same confirmed rows, ownership rules,
and duplicate exclusions as cash flow. They expose income, gross expenses,
purchase refunds, incoming debt settlements, and outgoing debt settlements by
currency, with approximate USD values when a rate exists. The month tiles name
these categories separately. Only confirmed income contributes to the income tile.
The journal's net expense equals gross expense minus purchase refunds.

Calendar cells show cash received and paid, including refunds and settlements.
The selected day explains this distinction. The legend uses symbolic examples,
while review and expected counts in the cells come from the API. Reading the
calendar does not create postings or modify financial records.

A legacy debt's `day` is its due date. The `settled` field records its actual settlement date.
Neither field proves when the loan was issued or originally received. The
calendar must not invent an initial cash movement on the due date. Showing both
loan legs requires a source-confirmed initial movement and a link that prevents
counting its bank statement twice. Until that is available, settlement visibility
alone does not establish complete loan cash flow or complete imported income.
Own-transfer classification and import completeness remain with their existing
finance workflows. This presentation change does not reclassify bank data.

### Synthetic reconciliation

The calendar regression uses these synthetic monthly totals. The cash columns
are the original daily flows summed over the month. The breakdown explains
the same money without creating additional entries.

| Currency | Cash in | Cash out | Income | Gross expenses | Refunds | Debt in | Debt out |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| USD | 105 | 20 | 100 | 20 | 5 | 0 | 0 |
| VND | 2,000,000 | 0 | 0 | 0 | 0 | 2,000,000 | 0 |
| UAH | 0 | 70 | 0 | 0 | 0 | 0 | 70 |

The journal shows USD 15 in net spending. The matched UAH 390 transfer contributes
zero. The two debt payments appear on the 15th and 16th, with no invented
movement on the due date. A separate browser fixture checks that the VND 140
deposit purchase still counts as spending.

## Own transfers and unmatched movements

A movement with no matched second leg remains an expense or income in the calendar
and in the input used to calculate the forecast. This also applies when the owner's
answer or category says «Перевод между своими счетами» or «Перевод себе».
Wording alone does not establish a pair. Repeated unmatched movements can therefore
contribute to the existing recurring-payment forecast under its usual rules.

A matched own-account transfer is excluded from both the actual income/expense
totals and the forecast input. Holds, other people's accounts, and duplicate
purchases retain their existing exclusions. This rule does not find a missing leg
or create a bank transaction. The existing finance readers handle pairing.

## Variable spending estimates

The month calendar also reads confirmed expense history to estimate variable spending
by category, account, and original currency. These are weekly windows, labelled
«Нерегулярные расходы», rather than synthetic transactions. The upcoming list shows both ends
of each window and its full amount. Calendar cells and selected-day details receive
only that day’s share, labelled «доля окна за день». Rounding remainders go to the
earliest days of the window, so daily center, lower and upper amounts each sum
exactly to the corresponding window total. Point plans retain their original date
and full amount. The month response keeps full windows in `expected` and exposes
per-day projections in `days[].entries`; `window_day` marks a daily window share.
Actual balances, historical rows and their totals are unchanged.

The baseline uses every complete Monday–Sunday week from the first purchase in the
category to the current owner-local week, skipping the account's incomplete first week. Recent weeks weigh more:
a week thirteen weeks ago counts half. At least four complete weeks and three active
weeks are required, and a category without purchases for eight weeks gets no estimate.
Weeks without expenses contribute zero. The weekly center is the weighted mean, so
categories bought less than every second week still reach the balance. The range is
the weighted middle half of the weeks; with low confidence it widens to the smallest
and largest week. A purchase above three times the category median is excluded as a
one-off only when fewer than three purchases have a comparable size, so a repeated
large shop stays. Partial future weeks are prorated by day and clipped to the selected
month; today and past days receive no estimate. The range describes historical
dispersion, not a confidence interval or a guarantee.

Only confirmed expenses with a named account qualify. Expenses without a category form
their own «Без категории» group. Existing duplicate,
foreign-account and matched-transfer exclusions apply. Unmatched transfer hints,
linked obligation payments, monthly plans and detected recurring series are excluded.
An explicit outgoing plan in the same category, account and currency suppresses that
category baseline conservatively; a matching planned recipient on that same account
is also excluded. Account identity uses `account_id`, not the display name. Legacy
names match only when neither side has an identifier; an unidentified plan cannot
suppress an identified account. Journal plan identities use the existing journal
account identity convention. Regular detection for variable-spending exclusions is
partitioned by account identity. Linked repayments are excluded only by the recorded
transaction identifier on that row. Another purchase with the same date, account,
currency and amount remains independent, including when the linked repayment is
incoming.
Estimates remain in their original currency; the existing calendar conversion names
missing rates. No plan, ledger record or transaction is created by this reader.

The estimate reports its sample week count and excluded outlier count. Import
completeness is unverified: absent rows alone cannot establish complete account
coverage. Categories without sufficient history stay unknown. Seasonality is not
estimated. Weekly calendar estimates alone do not establish a complete balance forecast
or confirm the completeness of future obligations.

## Persisted account inclusion

The centered chart saves account checkboxes through the existing
`POST /console/api/finance/balances/selection` endpoint. The `excluded` list
accepts stable account IDs, including accounts with negative balances. Settings
remain in the server-side `finance_balances` document per currency, with the
existing revision check. Reloading, signing in again, changing the period or
renaming an identified account retains its inclusion. Excluding every account
is supported and leaves the total unknown until accounts are included again.

The same saved selection controls balance totals, historical balance charts and
the centered forecast. It does not remove transactions from the journal or
change balances and payments. Source and currency filters remain local chart
filters. The existing `balances/shown` preference controls display separately.
Legacy account names are accepted only when they identify a single account;
an ambiguous name or stale revision returns 409 and requires a refresh.
Saving a selection replaces preferences for the available accounts in that
currency and retains preferences for accounts absent from the current data.
The centered response exposes `selection_revisions` per currency for conflict
checks and `selection_excluded` to retain exclusions outside the visible roster.
Zero accounts omitted from the centered controls keep their saved exclusion
when other checkboxes are changed; imported accounts without a confirmed
balance use the same saved inclusion setting.
Saving inclusion does not run the nightly refresh or change `nightly_as_of_day`.

## Daily estimates

After 02:00 owner-local time the dashboard worker saves one `finance_estimates/<date>`
document per day under the existing `VERA_FINANCE_CALENDAR_NIGHTLY` flag. It holds the
next occurrence of every regular income and expense and the usual week of every variable
category, each with account ID, category, currency, amount, range, confidence and sample
size. Failures are logged by type only and retried after five minutes. The pass creates no
plans, postings or payments, and each day keeps its own document.

The chart and the month calendar compute the same estimates live, so a payment that has
just arrived closes its forecast at once instead of waiting for the next night. The chart
receives the date of the latest saved document as `estimates_saved_on`: today, yesterday
before the night pass, otherwise `null`, which means the pass is not running.

Regular series may repeat monthly, quarterly or yearly. Quarterly series need three
occurrences. Yearly series need three, or two when the name says subscription, housing,
communication or hosting.

| Confidence | Regular series | Variable category |
| --- | --- | --- |
| high | six or more occurrences | 26 weeks, active in half of them, range no wider than the center |
| medium | three to five (four to five when quarterly or yearly) | eight weeks, four active |
| low | fewer, or part of the operations lack a purpose | shorter history |

Every forecast position in `items` carries `estimate`, its amount, range and confidence.
Each forecast day also has `plan`, the balance with owner plans only; it is `null`
without plans. An account with a known balance and nothing modelled continues flat, and
the coverage line says that future spending is not included. An unknown balance stays unknown.

The centered forecast uses a separate **as-of estimate** when today's exact
balance is unavailable: for each priced account only its last dated, confirmed
observation can seed the projection. No earlier value is inserted into today's
factual series; the count and oldest carried date are shown. Unknown balances and
unusable FX remain outside the anchor. The footer counts the single displayed
full or partial forecast's priced entries, including unattached entries only when
the partial projection actually includes them. Account-selection changes refresh
the top summary as well as the centered chart.

A café dividend estimate requires live, owned, positive payout reference evidence
with verified full-payee proof or separately confirmed purpose. At least three
positively evidenced months among the prior twelve completed months, with the
latest no more than three months before the forecast month, give a low-confidence
monthly window with a zero lower bound, not a cash posting. Unobserved months
do not mean zero and coverage/recency are disclosed. A plausible duplicate
bank/ledger income or dividend forecast, or an already observed payout in the
target month, suppresses the extra estimate. Poster retains a comment digest, not the
original comment; a generic ownership decision is not payment-purpose evidence.
The chart shows the number of unresolved payout references and active receivables
without structured due items. Free-text obligation terms are not interpreted as
precise dates or amounts. The established schedule/plan-item path remains the
only basis for actual dated obligation amounts; a missing schedule is visible,
never invented.

For an explicit owner-confirmed dividend designation use the existing
`finance/poster/review` decision with `mine: true, purpose: "dividend"` and the
fresh source fingerprint/turn token returned by its read. It is only accepted on
a live positive café dividend entry. This separate purpose decision is invalidated
by any source change; it enables forecast evidence but does not alter the reference
row's actual income/expense, balances or ledger. The ordinary ownership decision
does not set it. Existing owner review can undo the designation.

The existing obligation schedule can express a confirmed window without assigning
a payment date: `period: "once", due_earliest: YYYY-MM-DD, due_latest: YYYY-MM-DD`
or `period: "monthly", window: "month", start: YYYY-MM` with the confirmed amount
(and account if known). The generated plan item keeps `due_on` null; the forecast
has an explicit early/late timing envelope and an estimated center for display only.
An old floating deadline without a confirmed lower bound and undated text remain
unpredicted. No existing terms are parsed into a schedule automatically.

Historical `history_as_of` is a separate known-portion estimate. Each day uses only
confirmed observations at or before that day (including an earlier opening or
closing observation); missing FX remains excluded, unobserved accounts are not
zero-filled. The UI names priced account coverage and carried observations per
date, retains the exact fact points unchanged, and breaks the estimate line
when the coverage changes. This does not alter today's anchor or future plans.
