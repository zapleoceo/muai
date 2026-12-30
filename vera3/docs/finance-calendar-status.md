# Calendar refresh status

The owner calendar distinguishes the current forecast, calculated from the live journal,
from a successful materialized nightly refresh. Show the nightly marker only when
the owner calendar endpoint returns `nightly_as_of_day` for the selected month. A live
forecast with `as_of_day` alone is not evidence that the worker ran. Rendering this
status does not run a job or write any finance entries.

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
