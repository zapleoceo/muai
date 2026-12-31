# Stepan website demo

The existing page in zapleoceo/stepan2 at 371fd3b9 (app/api/_landing.py) posts message
and optional session to /demo/chat. Keep the HTML and assets on the website host.
The public product role uses only public facts. No lead delivery, tools, private
memory, client-supplied history or access to the rest of the dashboard.

## Staged activation

Leave disabled until the operator verifies an isolated AIbroker project with
subscription only, no paid fallback, no tools, no personal connectors, a pinned
codex-sub model and a resource limit. Do not reuse a Vera key. Configure only
the dashboard through a protected /etc/vera3/stepan-public.env file on Contabo
(Compose with optional env_file support). Use STEPAN_PUBLIC_BROKER_PROJECT_KEY,
and an independent random STEPAN_DEMO_INGRESS_KEY
of at least 32 characters. BROKER_URL comes from the normal deployment.
Keep these values out of logs and source control. Studio owns the instructions
and model of staff-stepan. Enable only after isolation is verified. No sources,
connectors, peers or lead are allowed. The public adapter reads this definition
and rules each turn and submits to the dedicated Broker project only.
Broker job retention applies separately to the in-process session lifetime.

Only proxy the exact POST /demo/chat from the HTTPS stepan2.zapleo.com virtual
host to the loopback dashboard. Overwrite X-Stepan-Ingress from a protected
include and X-Real-IP from the trusted peer. Strip cookies and authorization.
Limit the body to 16 KiB, disable automatic upstream retries and allow 65 s.
Never expose the other dashboard paths. Render replies as text.
Use one worker for the demo. Its in-memory sessions reset on restart, expire
after two hours and never exceed 500. Limits are per worker.

Before switching preserve old records, static files and nginx configuration.
Check TLS, widget, session isolation and health, then obtain independent review.
For rollback restore prior proxy and DNS, remove the dedicated env file and
recreate the dashboard. No database migration is required.
