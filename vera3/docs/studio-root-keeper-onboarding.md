# Studio root keeper OAuth onboarding

This runbook connects DOT and Duet to Studio through two independent, durable Hub identities. It uses the existing Room, memory, Hub and OAuth implementation. It does not create an OAuth grant, approve consent for the owner, or prove a live connection by itself.

## Fixed boundaries

- `dot-keeper` returns only the `DOT` session under principal `dot`.
- `duet-keeper` returns only the `Duet` session under principal `claude-duet`.
- Each new Hub agent is limited to `vera/room` and `vera/memory` for Studio work. Do not use `*`, `@developer`, a project-wide grant, or any external connector.
- The existing `dot` and `claude-duet` connections remain unchanged until both new connections pass the live checks below.
- The owner approves each new OAuth grant personally. No password, bearer token, recovery key, handle, client secret, or shared developer credential belongs in a chat, card, command argument, or this repository.
- Deployment and a nonzero `root_seats()` count are configuration checks, not proof of connection.

The release compose default admits the existing Claude callback host alongside ChatGPT so that Duet can complete standard dynamic registration. It deliberately does not activate either keeper or reactivate a pre-existing keeper grant: `ROOM_ROOT_SEAT` and the OAuth actor list stay closed until the live inventory. The operator sets both values only after that review. The callback default is recorded in [the behavior flag registry](./flags.md).

## 1. Inventory before any write

Run these read-only checks as the release operator. Save the output as technical evidence outside Git; do not paste client identifiers or private content into the task card.

List only the relevant Hub agents, without token hashes or prefixes that could help identify a credential:

```bash
docker exec vera3-postgres psql -U vera -d vera -P pager=off -c "
SELECT name, allow, enabled, tools_mode, last_seen_at
FROM hub_agents
WHERE name IN ('dot', 'claude-duet', 'dot-keeper', 'duet-keeper')
ORDER BY name;"
```

Inventory current Hub OAuth clients and grants. The query returns no bearer value or token hash. Access and refresh rows from one family belong to one login; do not count them as two independent keepers.

```bash
docker exec vera3-postgres psql -U vera -d vera -P pager=off -c "
SELECT actor, client_id, kind, family_id, expires_at,
       expires_at > now() AS live,
       data_json->>'resource' AS resource,
       data_json->'scopes' AS scopes
FROM room_oauth_grants
WHERE actor IN ('dot', 'claude-duet', 'dot-keeper', 'duet-keeper')
  AND data_json->>'resource' = 'https://dima.veranda.my/hub/mcp'
ORDER BY actor, client_id, family_id, kind;"
```

Check the non-secret admission settings in both processes:

```bash
docker exec vera3-mcp python -c \
  'from vera_mcp.room_oauth_config import allowed_redirect_hosts, enabled; print({"oauth": enabled(), "redirects": sorted(allowed_redirect_hosts())})'
docker exec vera3-mcp python -c \
  'import os; print({"pult_clients": os.getenv("PULT_MCP_CLIENTS", "")})'
docker exec vera3-mcp python -c \
  'from vera_shared.hub.oauth import hub_actors; print(sorted(hub_actors()))'
docker exec vera3-mcp-hub python -c \
  'from vera_shared.hub.oauth import hub_actors; print(sorted(hub_actors()))'
docker exec vera3-mcp python -c \
  'from vera_mcp.root_seat import root_seats; print([(s.agent, s.principal, s.session) for s in root_seats()])'
```

Required state before owner consent:

1. OAuth is enabled, and both existing callback hosts are admitted.
2. `PULT_MCP_CLIENTS` admits the existing principals `dot` and `claude-duet`; the keeper names do not need to be added because the middleware maps a seated call to its principal.
3. Both processes allow `dot-keeper` and `duet-keeper` for Hub OAuth while retaining every reviewed existing actor.
4. A pre-existing keeper row has exactly the two intended connector grants and is enabled. A disabled row, an unexpected grant, an ambiguous client history, or evidence of a shared developer login is a stop condition for owner review. Do not silently enable, broaden, narrow, rotate, or delete that row.
5. Any additional existing root seat or OAuth actor is preserved deliberately. If the inventory differs from the documented baseline, stop and have PM review a merged setting instead of copying the baseline over it.

## 2. Prepare only missing Hub agent rows

If and only if the inventory shows that a keeper is absent, create it with the two narrow grants. The CLI prints a static agent token once even though this onboarding uses OAuth; discard that output without reading, copying, or storing it. Never use that token for the keeper.

```bash
docker exec vera3-mcp-hub python -m vera_hub.cli \
  agent-create dot-keeper vera/room vera/memory > /dev/null
docker exec vera3-mcp-hub python -m vera_hub.cli \
  agent-create duet-keeper vera/room vera/memory > /dev/null
```

Do not run a command for a row that already exists. Repeat the inventory after creation and confirm that the existing `dot` and `claude-duet` rows are unchanged.

If production overrides the release defaults in `infra/.env` and the inventory matches the documented baseline exactly, set these two values explicitly. Otherwise use the PM-reviewed merge from the preceding stop condition:

```dotenv
ROOM_ROOT_SEAT=dot-keeper:dot:DOT,duet-keeper:claude-duet:Duet
HUB_OAUTH_ACTORS=claude-duet,dot,claude-cloud,dot-keeper,duet-keeper
```

From the Vera infra directory, apply the reviewed configuration without touching other services:

```bash
docker compose up -d --no-deps mcp mcp-hub
docker exec vera3-mcp python -c \
  'from vera_mcp.root_seat import root_seats; print([(s.agent, s.principal, s.session) for s in root_seats()])'
```

The last command must print exactly the two mappings. `count=2` means that the mapping is loaded; it still does not mean that either OAuth client connected.

## 3. The single owner operation

PM should send this request privately to the owner through DOT or Duet, not to a shared developer chat:

> Complete one Studio onboarding operation with two independent consents. In the DOT private chat, connect the [Vera Hub MCP connector](https://dima.veranda.my/hub/mcp) and on the Vera consent page select `dot-keeper`. In the Duet private chat, connect the same Hub and select `duet-keeper`. Approve only the Hub access requested by the standard page. Keep the existing connectors unchanged. Do not send passwords, tokens, or other credentials. Tell PM when both consents are complete.

If a client refuses to add a separate connector for the existing Hub address, stop that path and return the exact refusal to PM. Do not remove the working connector, reuse the shared developer identity, imitate consent, or work around the client restriction. PM needs an owner decision on the replacement sequence; the new connection must be confirmed before the old one is removed.

## 4. Required live acceptance

Record the release SHA, UTC time, keeper, operation, status and stable public instance ID for every check. Keep bearer values, token hashes, client secrets and handles out of evidence.

### OAuth and stable identity

1. Repeat the OAuth inventory. Each keeper must have a live Hub grant with scope `hub:use`, its own client and its own grant family. No new external resource or scope is acceptable.
2. Start a fresh DOT runtime without the previous handle and register through `dot-keeper`. Repeat in a second fresh runtime. The second registration must return the same `instance_id`, session `DOT`, a later epoch and `recovered=true`; the old handle must be stale.
3. Repeat the same two-fresh-runtime check through `duet-keeper`, expecting session `Duet` and its own stable instance. DOT and Duet must not share an instance or grant family.

### Studio read and reversible administration

For each keeper independently:

1. Call `pult_catalog` with a Studio filter and confirm that the catalog contains Studio reads and writes.
2. Call `pult_call` with `GET studio/settings`; require a successful response and record only the status and technical key count.
3. Read the numeric `monitor_ok_streak` setting. Change it by one, read it back, then restore the exact original value and read it back again. This is the reversible technical administration probe; do not run an agent, submit a Broker job, send a message, or inspect personal data. Restore the value even if a later assertion fails.

A successful deployment without these calls is not acceptance.

### Refusals, scope and lease fencing

Use only synthetic Office data prepared for this check:

1. An owner-only access question must still return the owner refusal and remain open for both keepers.
2. An ordinary non-keeper developer must not see or call the Pult tools, must not recover `DOT` or `Duet`, and must receive the ordinary refusal. Do not give that developer a keeper credential for the test.
3. Claim a synthetic card, reconnect the same keeper and verify the documented epoch and fencing transition. The stale handle and stale fencing value must fail; the other keeper must not take the private session or lease.
4. Temporarily disable one new Hub agent with `agent-set <name> --disable`. Its next call must fail while the other keeper's Studio read still succeeds. Re-enable it immediately and verify recovery. Repeat for the other agent. This checks independence without revoking either OAuth grant or changing the old connections.

## 5. Completion and rollback

Close the onboarding only after PM has the release version and all live results above. Separately report any skipped fresh runtime, negative, restoration, or fencing check.

To roll back only the new path, disable `dot-keeper` and `duet-keeper` and clear `ROOM_ROOT_SEAT`. The owner may also revoke the two new OAuth families. Do not disable or rotate the pre-existing `dot` and `claude-duet` connections as part of this rollback.

Related behavior: [session recovery through a Hub keeper](./office-lease-identity.md#возврат-сессии-с-правами-по-входу-хаба-без-handle-и-ключа) and [Studio access through Pult MCP](./pult-mcp.md#dot-and-duet-studio-access).
