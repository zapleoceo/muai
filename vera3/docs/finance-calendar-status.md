# Calendar refresh status

The owner calendar distinguishes the current forecast, calculated from the live journal,
from a successful materialized nightly refresh. Show the nightly marker only when
the owner calendar endpoint returns `nightly_as_of_day` for the selected month. A live
forecast with `as_of_day` alone is not evidence that the worker ran. Rendering this
status does not run a job or write any finance entries.

## Own transfers and unmatched movements

A movement with no matched second leg remains an expense or income in the calendar
and in the input used to calculate the forecast. This also applies when the owner's
answer or category says «Перевод между своими счетами» or «Перевод себе»:
wording alone does not establish a pair. Repeated unmatched movements can therefore
contribute to the existing recurring-payment forecast under its usual rules.

A matched own-account transfer is excluded from both the actual income/expense
totals and the forecast input. Holds, other people's accounts, and duplicate
purchases retain their existing exclusions. This rule does not find a missing leg
or create a bank transaction; pairing is handled by the existing finance readers.
