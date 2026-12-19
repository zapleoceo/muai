# Calendar refresh status

The owner calendar distinguishes the current forecast, calculated from the live journal,
from a successful materialized nightly refresh. Show the nightly marker only when
the owner calendar endpoint returns `nightly_as_of_day` for the selected month. A live
forecast with `as_of_day` alone is not evidence that the worker ran. Rendering this
status does not run a job or write any finance entries.
