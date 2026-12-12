# Office v2: routing and triage first slice

This draft implements the pure routing layer from `office-ports.md`. The caller provides an authoritative per-task executor allowlist and current, server-verified capacity, readiness, and quota snapshots. The result is a candidate order, not permission to claim or a durable lease. Recheck eligibility and epoch in the dispatch transaction.

The rule version and inputs determine the result. Pins may influence order but do not override access, readiness, capacity, pause, or quota. An unavailable explicit pin returns `pin_unavailable`; old advisory results cannot reorder current candidates.

The background triage boundary checks the selected model's subscription and batch lane, sends only an authorized routing summary, and validates the response against the candidate set. No paid fallback. Its persistence adapter must atomically reject stale, already-applied, accepted or leased advice. Do not call it in the synchronous acceptance path.

Focused checks: `pytest tests/unit/test_office_routing_policy.py` from `vera3`. Real ModelGateway, persistence and dispatch adapters are not included here.

## Python API

- `RoutingRule` is a versioned task-type rule containing tier priority.
- `RoutingInput` contains the task, epoch and authoritative executor allowlist. `ExecutorSnapshot` provides server-verified state, capacity and subscriptions; `OwnerPin` records an explicit executor or model preference.
- `route` returns a `RoutingDecision`: ordered eligible executor IDs, the rule version, and a reason. `TriageAdvice` applies only to the current offer epoch.
- `TriageWork` supplies a pre-accept background request. `suggest` validates the model result and calls `TriageInbox` to enforce the final atomic pre-accept check.
