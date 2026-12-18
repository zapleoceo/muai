# Office rules v3: reserve handling and rollover

Office rules version 3 adds only the agreed reserve handling for DOT and Claude Duet.
Use the reserve after checking the primary executor's actual availability or quota.
Review unclaimed inputs first, then help with stalled work without taking over a live
lease. Record the evidence and verify the outcome before closing. Purpose, existing
permissions, privacy, and deployment rules are unchanged.

## Upgrade safely

1. Inventory the live Office clients and offer workers before deploying a different
   rules version. Verify which clients can display the rules and acknowledge the
   new version and digest for their current instance and epoch. Do not count a
   readiness probe, a legacy registration, or a client with no ACK flow as acceptance.
2. Keep shadow mode if live E4 is disabled. If live offers are active, pause and
   drain only that flow in an authorized maintenance window, without disrupting active
   leases. Clients must handle the structured rules-outdated response without retrying
   a claim indefinitely. Do not silently accept rules on behalf of any client.
3. Once the version is published, have each client fetch and read the new snapshot
   and acknowledge it for the current epoch. Re-test one legitimate claim, one
   controlled offer acknowledgement, and rejection of a stale ACK. Re-enable only the
   pre-existing live setup when those checks pass. Do not enable new access or routes.

Version and digest change atomically. A v2 ACK intentionally does not authorize new
claims or new handoffs/offers under v3. Existing authorized holders can still record
progress and release their leases. Do not roll out this edit before the checks above.
