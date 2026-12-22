"""Discovery OAuth сверх того, что публикует SDK: метаданные сервера и ресурс памяти.

SDK объявляет только конфиденциальных клиентов и знает один ресурс (комнату).
claude.ai регистрируется публичным клиентом и подключает память отдельным URL,
поэтому эти два документа собираются здесь.
"""
from __future__ import annotations

from starlette.responses import JSONResponse
from vera_shared import telegram_duet as duet
from vera_shared.hub.oauth import HUB_METADATA_PATH, HUB_RESOURCE, HUB_SCOPES

from vera_mcp.oauth_realms import MEMORY_PATH, MEMORY_RESOURCE, MEMORY_SCOPES
from vera_mcp.room_oauth_config import PUBLIC_ORIGIN, settings

AS_METADATA_PATH = "/.well-known/oauth-authorization-server"
MEMORY_METADATA_PATH = f"/.well-known/oauth-protected-resource{MEMORY_PATH}"
MEMORY_METADATA_URL = f"{PUBLIC_ORIGIN}{MEMORY_METADATA_PATH}"
TELEGRAM_METADATA_PATH = f"/.well-known/oauth-protected-resource{duet.PATH}"
_HEADERS = {"Cache-Control": "public, max-age=3600", "Access-Control-Allow-Origin": "*"}


def authorization_server_metadata() -> dict:
    from mcp.server.auth.routes import build_metadata

    auth = settings()
    metadata = build_metadata(auth.issuer_url, auth.service_documentation_url,
                              auth.client_registration_options, auth.revocation_options)
    body = metadata.model_dump(mode="json", by_alias=True, exclude_none=True)
    for key in ("token_endpoint_auth_methods_supported",
                "revocation_endpoint_auth_methods_supported"):
        body[key] = [*body.get(key, []), "none"]
    return body


def memory_resource_metadata() -> dict:
    # Строкой точно как `issuer` сервера (со слешем): клиент сверяет их посимвольно.
    return {"resource": MEMORY_RESOURCE, "authorization_servers": [str(settings().issuer_url)],
            "scopes_supported": MEMORY_SCOPES, "bearer_methods_supported": ["header"],
            "resource_name": "Vera memory"}


def discovery_response(path: str) -> JSONResponse | None:
    if path == AS_METADATA_PATH:
        return JSONResponse(authorization_server_metadata(), headers=_HEADERS)
    if path == TELEGRAM_METADATA_PATH:
        if not duet.discovery_enabled():
            return JSONResponse({"error": "not_enabled"}, status_code=404)
        return JSONResponse({"resource": duet.RESOURCE, "resource_name": "Telegram for Claude Duet",
                             "authorization_servers": [str(settings().issuer_url)],
                             "scopes_supported": duet.SCOPES,
                             "bearer_methods_supported": ["header"]}, headers=_HEADERS)
    if path == MEMORY_METADATA_PATH:
        return JSONResponse(memory_resource_metadata(), headers=_HEADERS)
    if path == HUB_METADATA_PATH:
        return JSONResponse({"resource": HUB_RESOURCE, "resource_name": "Vera MCP hub",
                             "authorization_servers": [str(settings().issuer_url)],
                             "scopes_supported": HUB_SCOPES,
                             "bearer_methods_supported": ["header"]}, headers=_HEADERS)
    return None


def memory_challenge() -> str:
    return (f'Bearer resource_metadata="{MEMORY_METADATA_URL}", '
            f'scope="{" ".join(MEMORY_SCOPES)}"')
