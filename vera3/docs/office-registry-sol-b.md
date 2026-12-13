# Office v2: executor readiness first slice

`office/registry/readiness.py` is a pure decision module. It does not grant task access, create offers, allocate leases, or send notices. The server owns initial eligibility, the current epoch and active probe; an adapter must authenticate and lock the relevant rows before persisting a transition.

A verified, current probe establishes readiness. A wait may extend only unexpired readiness, not a task lease. Reconnect clears old readiness; disabled stays disabled. Self-reports cannot assert ready. Ready deadlines and probe expiry use an aware, injected clock.

The database stores a challenge digest, not the plaintext. The adapter must plan safe replay or authoritative renewal without exposing challenges in logs. Probe state is separate from real offers and does not count toward acceptance SLA.

Focused checks: `pytest tests/unit/test_office_registry_readiness.py` from `vera3`. PostgreSQL persistence, the MCP adapter and browser integration are not included here.

## Python API

- `Readiness` is the server's executor status for a given epoch. `ProbeRecord` stores the digest, expiry and state of the current probe. `Answer` carries the proposed executor state, probe state and client verdict.
- `issue_probe` creates a separate readiness challenge; `answer_probe` checks its identity, expiry, state and response before moving the executor to ready.
- `expire_readiness` clears expired readiness; `refresh_on_wait` can extend only a current, unexpired ready executor.
- `self_report` accepts only executor-owned statuses. `reconnect` clears readiness when the server assigns a new epoch.
