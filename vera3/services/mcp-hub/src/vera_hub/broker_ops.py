"""Операции Брокера для коннектора `aib/broker`: всё, что владелец делает в пульте Брокера.

Одна строка — одна ручка AIbroker `/management/*`. Новая ручка агентам не видна, пока её не
впишут сюда. Нет в списке намеренно: `rotate-token` проекта (новый ключ нельзя показать агенту,
а старый перестал бы работать) и CSV запросов (то же отдаёт `requests.list`).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Kind = Literal["read", "write", "run"]


@dataclass(frozen=True)
class Op:
    name: str
    kind: Kind
    method: str
    path: str  # `{имя}` — обязательный параметр пути
    scope: str
    about: str
    query: tuple[str, ...] = ()
    body: str = ""  # подсказка по телу; точную проверку делает Брокер

    def view(self) -> dict[str, object]:
        out: dict[str, object] = {"operation": self.name, "tool": self.kind, "about": self.about,
                                  "scope": self.scope}
        if required := self.path_params():
            out["params_required"] = list(required)
        if self.query:
            out["params_optional"] = list(self.query)
        if self.body:
            out["body"] = self.body
        return out

    def path_params(self) -> tuple[str, ...]:
        return tuple(part[1:-1] for part in self.path.split("/") if part.startswith("{"))


_REQUEST_FILTERS = (
    "range", "from", "to", "tz", "page", "project", "workflow", "capability", "provider", "model",
    "status", "type", "label", "q", "request_id", "project_name", "provider_name", "model_name",
    "request_kind", "latency_min", "latency_max", "tokens_min", "tokens_max", "cost_min",
    "cost_max", "sort", "dir")
_VERSION_BODY = ("{steps:[{provider, model?, tier?:free|paid, timeout_ms?, follow_latest?}], "
                 "kind?:request_type|agent|system, capability?, deadline_ms?, max_concurrency?, "
                 "budget_usd_day?, data_policy?:personal_ok|no_personal, json_required?, note?}")
_SNIFFER = " agent.sniffer меняет только Дмитрий, по его прямому слову."
_KEY_FIELDS = ("tier?:free|paid|trial, scopes?:[], is_reserve?, daily_cost_cap_usd?, account_id?, "
               "manual_req_limit?, manual_tok_limit?, manual_tok_in_limit?, manual_tok_out_limit?")

_READ = (
    Op("overview", "read", "GET", "/overview", "observability:read, usage:read",
       "Traffic, errors, spend, providers and queue state for 24h, 7d or 30d.", ("period",)),
    Op("usage", "read", "GET", "/usage", "usage:read",
       "Spend and requests of all projects by project, capability and day (default: this month).",
       ("from", "to")),
    Op("health", "read", "GET", "/health", "queues:read",
       "Providers now: keys usable, cooling down, dead; spend today, calls and errors in 1 h."),
    Op("requests.list", "read", "GET", "/requests", "observability:read",
       "Calls of all projects, 50 per page. range: today|7d|30d|all; status: ok|failed|pending; "
       "type and request_kind: job|direct|agent; project is an id.", _REQUEST_FILTERS),
    Op("requests.get", "read", "GET", "/requests/{ref}", "observability:read",
       "One call with every provider attempt; ref comes from requests.list."),
    Op("requests.queue", "read", "GET", "/requests/queue", "observability:read",
       "Jobs by state, the oldest waiting ones, stuck flags."),
    Op("audit.list", "read", "GET", "/audit", "observability:read",
       "The Broker journal: who changed what. Hub agents are written as hub:<agent>.",
       ("before", "actor", "action")),
    Op("holds.list", "read", "GET", "/holds", "observability:read",
       "Money held for calls with an unknown outcome.", ("page", "project", "kind", "aged")),
    Op("settings.get", "read", "GET", "/settings", "observability:read",
       "Broker version, global daily cap, retention.", ("tz",)),
    Op("projects.list", "read", "GET", "/projects", "projects:read",
       "Projects with limits; `version` is needed for projects.limits."),
    Op("projects.get", "read", "GET", "/projects/{project_id}", "projects:manage",
       "One project: scopes, status, subscription access, limits."),
    Op("projects.options", "read", "GET", "/project-options", "projects:manage",
       "Known scopes, subscription models and accounts for project settings."),
    Op("queues.list", "read", "GET", "/queues", "queues:read",
       "Model chains (route queues) with all versions and steps."),
    Op("queues.get", "read", "GET", "/queues/{name}", "queues:read", "One model chain."),
    Op("queues.stats", "read", "GET", "/queues/{name}/stats", "queues:read",
       "Jobs, share of each step and spend of a chain for the last hours (1..168).", ("hours",)),
    Op("queues.check", "read", "POST", "/queues/{name}/versions/{version}/check", "queues:read",
       "Check a saved version against the rules. Calls no provider, changes nothing."),
    Op("models.list", "read", "GET", "/models", "providers:manage",
       "Models and providers: enabled, price, abilities, last probe."),
    Op("providers.list", "read", "GET", "/providers", "providers:manage",
       "Providers and their keys: state, quotas, caps. Key values are never returned."),
    Op("subscriptions.list", "read", "GET", "/subscriptions", "subscriptions:manage",
       "Subscription accounts: sign-in state, offered models."),
    Op("subscriptions.login_status", "read", "GET",
       "/subscriptions/{provider}/{account_id}/login", "subscriptions:manage",
       "The running sign-in of one account, with the vendor link when it waits for a code."),
    Op("jobs.get", "read", "GET", "/projects/{project_id}/jobs/{job_id}", "jobs:read",
       "State and result of a run; wait: up to 25 s. A clip or image comes as result_url, "
       "valid for one hour.", ("wait",)),
)
_WRITE = (
    Op("projects.create", "write", "POST", "/projects", "projects:manage",
       "New project. Its key is not shown: the owner issues it in the console.",
       body="{name, daily_cost_cap_usd, allowed_scopes?:[], total_request_cap?, owner_email?, "
            "notes?}"),
    Op("projects.edit", "write", "PATCH", "/projects/{project_id}", "projects:manage",
       "Name, contact, scopes, notes, on/off.",
       body="{name?, owner_email?, allowed_scopes?:[], is_active?, notes?}"),
    Op("projects.limits", "write", "PATCH", "/projects/{project_id}/limits", "limits:write",
       "Cost and request caps. null removes a cap and needs confirm_clear:true.",
       body="{version (from projects.list), daily_cost_cap_usd?, monthly_cost_cap_usd?, "
            "total_request_cap?, confirm_clear?}"),
    Op("projects.agent", "write", "PUT", "/projects/{project_id}/agent", "projects:manage",
       "Subscription models and accounts the project may use (replaces the current choice).",
       body="{enabled, account_only, models?:[], accounts:[]}; values from projects.options"),
    Op("projects.delete", "write", "DELETE", "/projects/{project_id}", "projects:manage",
       "Delete the project and its queued jobs. Cannot be undone."),
    Op("queues.save", "write", "POST", "/queues/{name}/save", "queues:write",
       "Save a chain and make it active at once." + _SNIFFER,
       body=_VERSION_BODY[:-1] + ", expected_current (active_version you saw, null for a new "
            "chain), op (new 32 lowercase hex)}"),
    Op("queues.draft", "write", "POST", "/queues/{name}/versions", "queues:write",
       "Save a draft version without switching to it." + _SNIFFER, body=_VERSION_BODY),
    Op("queues.activate", "write", "POST", "/queues/{name}/versions/{version}/activate",
       "queues:write", "Switch a chain to a saved version." + _SNIFFER, body="{op (8-64 chars)}, optional"),
    Op("queues.rollback", "write", "POST", "/queues/{name}/rollback", "queues:write",
       "Return a chain to an earlier version; 0 is the built-in chain or inactive." + _SNIFFER,
       body="{expected_current, to (see rollback_to in queues.get), op (8-64 chars)}"),
    Op("models.add", "write", "POST", "/models", "providers:manage",
       "Add a model and probe it with one short real call (may cost a fraction of a cent).",
       body="{provider, model, price?:{input_usd_per_mtok, output_usd_per_mtok, "
            "cache_read_usd_per_mtok?}, abilities?:{text, vision, tools, embeddings, "
            "context_tokens?}, note?}"),
    Op("models.edit", "write", "PATCH", "/models", "providers:manage",
       "Switch a model on or off, set its price or abilities.",
       body="{id, enabled?, price?, abilities?}"),
    Op("models.probe", "write", "POST", "/models/probe", "providers:manage",
       "One short real call; success switches a new model on.", body="{id}"),
    Op("models.provider_save", "write", "PUT", "/models/providers/{name}", "providers:manage",
       "Add or change an OpenAI-compatible provider. Only a key saved for this provider; with a "
       "saved key the address is changed by the owner in the console.",
       body="{base_url, key_id? (id of a key saved for this provider)}"),
    Op("provider_keys.create", "write", "POST", "/providers/keys", "providers:manage",
       "Save a provider key. It is stored encrypted and never returned; a key typed in a chat "
       "stays in that chat, so the console is the better place.",
       body="{provider, label, token, " + _KEY_FIELDS + "}"),
    Op("provider_keys.edit", "write", "PATCH", "/providers/keys/{key_id}", "providers:manage",
       "Change a key's settings, switch it on or off, replace its value.",
       body="{label?, is_active?, token?, " + _KEY_FIELDS + "}"),
    Op("provider_keys.test", "write", "POST", "/providers/keys/{key_id}/test", "providers:manage",
       "Probe a key with the provider (a paid key may be billed for a tiny call)."),
    Op("provider_keys.delete", "write", "DELETE", "/providers/keys/{key_id}", "providers:manage",
       "Delete a provider key. Cannot be undone."),
    Op("subscriptions.login_start", "write", "POST",
       "/subscriptions/{provider}/{account_id}/login", "subscriptions:manage",
       "Start a sign-in of a subscription account; the owner opens the link."),
    Op("subscriptions.login_code", "write", "POST", "/subscriptions/login/{session_id}/code",
       "subscriptions:manage", "Pass the owner's sign-in code.", body="{code}"),
    Op("subscriptions.login_cancel", "write", "POST", "/subscriptions/login/{session_id}/cancel",
       "subscriptions:manage", "Cancel a sign-in."),
    Op("jobs.cancel", "write", "POST", "/projects/{project_id}/jobs/{job_id}/cancel", "jobs:run",
       "Cancel a run. A call already sent to the provider may still be billed."),
)
_RUN = (
    Op("jobs.run", "run", "POST", "/projects/{project_id}/jobs", "jobs:run",
       "Run a text model for a project: by queue (chain), by capability (chat:fast, chat:smart, "
       "vision, ...) or with a pinned model.", ("queue", "capability"),
       "{messages:[{role, content}], model?, max_tokens?, temperature?, response_format?, "
       "key_tier?:auto|free|paid, no_paid?, tools?, tool_choice?, priority?, trace_id?, workflow?, "
       "labels?} and the other fields of Broker POST /v1/jobs"),
    Op("jobs.video", "run", "POST", "/projects/{project_id}/video-jobs", "jobs:run",
       "Generate a paid video clip (the project needs llm:video, for heygen also "
       "llm:video:heygen).", ("queue",),
       "{prompt, provider?:gemini|heygen, duration_s?, aspect_ratio?:9:16|16:9|1:1, resolution?, "
       "image_base64?, image_mime?, image_role?, end_on_image?, model?, confirm_paid_generation "
       "(true is required with queue)} or {provider:vivix, model, inputs}"),
    Op("jobs.image", "run", "POST", "/projects/{project_id}/image-jobs", "jobs:run",
       "Generate a paid image (the project needs llm:image).",
       body="{prompt, references?:[], aspect_ratio?, image_size?:1K|2K|4K, model?, "
            "key_tier?, priority?, trace_id?, workflow?, labels?}"),
)
OPS: dict[str, Op] = {op.name: op for op in _READ + _WRITE + _RUN}
