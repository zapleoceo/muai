# Office kanban

`/office/hourly` is an owner-only, read-only kanban for current Room coordination.
The six user columns derive from the existing Room status projection; freshness and
blocker confidence are separate fields. The default view omits completed and
cancelled task records. `?show_closed=true` includes them without changing their
history. A card opens an accessible native dialog and loads its detail through
`/office/hourly/detail/{room}/{task_id}`. Its `office_hourly_detail` endpoint
retains the owner gate and `Cache-Control: private, no-store`. `modal_body`
escapes and redacts source text,
and `load_recent_task_events` provides the latest 200 audit events for the dialog.
Card text wraps within each column, including narrow desktop and mobile widths;
the card rule overrides the dashboard's global `button` no-wrap style. The
Office navigation wraps on narrow phones so it does not widen the document.

This view does not authorize task claims, cancellation, status changes, Jira
backlog mirroring, or recovery. The Room task source remains authoritative for
execution and audit history.
