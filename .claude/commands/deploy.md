# /deploy

Ship `master` to production (Vera 3 on Hetzner).

## Preferred path — let CI do it

```bash
git push origin master
```

The workflow checks docs, static quality, pytest with coverage and Chromium.
Pull requests with Docker input changes also build the affected images.
The VPS builds the production images once and verifies the running services.
Confirm the workflow reported `deployed-sha:` for the reviewed commit before
declaring the release complete.

## Manual workflow run

```bash
gh workflow run deploy.yml --ref master
```

The manual run uses the same checks and deploys its verified SHA.

## Single service, without a full redeploy

```bash
ssh hetzner-root "cd /var/www/vera3/infra && docker compose up -d --build --no-deps gateway"
```

Valid services: `gateway`, `dashboard`, `brain-search`, `brain-triage`,
`bot-telegram`, `ingestor-gmail`, `ingestor-telegram`,
`ingestor-instagram`, `media-worker`, `postgres`, `prune`.

## Verify

```bash
ssh hetzner-root "cd /var/www/muai-checkout && git log --oneline -1"
```

Compare to local `git log --oneline -1`, then tail the service you
touched (see `/logs`).

## Rules

- Never `git push --force`, never `git reset --hard` on the server.
- Never `docker compose down -v` — it destroys the Postgres volume.
- A release that fails returns to the last healthy version by itself (exit 12). Exit 22 means it
  stopped before the containers changed, exit 21 means the return failed and a person is needed.
- Roll back a release that passed its checks: `ssh hetzner-root bash
  /var/www/muai-checkout/vera3/scripts/rollback_release.sh`. Then revert the commit in `master`,
  or the next release brings it back. See `vera3/docs/deploy-ops.md`, section «Откат».
- **Server-side edits are not durable.** The next `vera3-deploy` rsyncs
  `--delete` over `/var/www/vera3/`. Any live hotfix must be committed and
  pushed to `master` or it silently reverts. This already burned ~20 files
  in 2026-07.
