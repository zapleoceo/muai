# Security rules
- Secrets come from environment variables. A committed secret is rotated at once and removed from history.
- Admin routes keep `require_owner`; `OWNER_TELEGRAM_ID` gates the dashboard, never a user-supplied ID.
- Never log message content at INFO level.
- Ask the owner before deleting data (DROP, TRUNCATE, DELETE).
- `docker.sock` is mounted only in the `prune` container (`vera3/infra/docker-compose.yml`). Its cleanup stays
  `image prune -f` without `-a`, never `system prune -a`: the daemon is shared with `aibroker-*` and `stepan2-*`.
