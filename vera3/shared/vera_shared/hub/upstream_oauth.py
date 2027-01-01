"""OAuth-клиент хаба: вход в чужой MCP-сервер по его собственным метаданным.

Только протокол (RFC 9728, 8414, 7591, 7636, 8707, 9207), без БД и экрана. Ошибка несёт
короткий код: текст чужого сервера не попадает ни в журнал, ни на экран.
"""
from __future__ import annotations

import base64
import hashlib
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import httpx

TIMEOUT_S = 15.0
EARLY_S = 120
CLIENT_NAME = "Vera MCP hub"
# порядок выбора: у клиента с секретом сервер сообщает срок регистрации
_METHODS = ("client_secret_basic", "client_secret_post", "none")
_REGISTRATION_GRANTS = ("authorization_code", "refresh_token")
_TEMPORARY = {"temporarily_unavailable", "server_error", "slow_down"}
META_ADS_URL = "https://mcp.facebook.com/ads"
META_ADS_ISSUER = "https://www.facebook.com/ads"
#: без них входа нет; остальные права просим, если сервер Meta их объявил
META_ADS_READ_SCOPES = ("ads_mcp_management", "ads_read")
META_ADS_SCOPES = (*META_ADS_READ_SCOPES, "ads_management", "business_management", "catalog_management",
                   "pages_show_list", "pages_manage_ads", "instagram_basic",
                   "facebook_branded_content_ads_brand", "instagram_branded_content_ads_brand")
_META_ADS_AUTHORIZE = re.compile(r"https://www\.facebook\.com/v[0-9]+\.[0-9]+/dialog/oauth")
_META_ADS_TOKEN = re.compile(r"https://graph\.facebook\.com/v[0-9]+\.[0-9]+/oauth/access_token")


class OAuthError(Exception):
    """`reason`: unsupported | issuer | unavailable | rejected | client | registration_required | scope."""

    def __init__(self, reason: str, *, stage: str = "", status: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.stage = stage
        self.status = status


@dataclass(frozen=True)
class AuthServer:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str
    auth_method: str
    scopes: tuple[str, ...] = ()
    resource: str = ""
    iss_required: bool = False
    registration_grants: tuple[str, ...] = _REGISTRATION_GRANTS


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


async def _metadata(http: httpx.AsyncClient, urls: list[str]) -> dict[str, Any]:
    for url in urls:
        try:
            response = await http.get(url, headers={"Accept": "application/json"}, timeout=TIMEOUT_S)
        except httpx.HTTPError as exc:
            raise OAuthError("unavailable") from exc
        if response.status_code >= 500 or response.status_code == 429:
            raise OAuthError("unavailable")
        if response.status_code == 200 and (body := _json(response)):
            return body
    return {}


def _strings(value: Any) -> tuple[str, ...]:
    return tuple(v for v in value if isinstance(v, str) and v) if isinstance(value, list) else ()


def _https(value: Any) -> str:
    if not isinstance(value, str) or urlsplit(value).scheme != "https" or not urlsplit(value).hostname:
        raise OAuthError("unsupported")
    return value


def _covers(resource: str, url: str) -> bool:
    """Ресурс из метаданных — этот же адрес или его начало на том же сервере."""
    a, b = urlsplit(resource), urlsplit(url)
    path = a.path.rstrip("/")
    return (a.scheme, a.netloc) == (b.scheme, b.netloc) and (b.path + "/").startswith(path + "/")


async def discover(http: httpx.AsyncClient, url: str, *, meta_public: bool = False) -> AuthServer:
    """Сервер входа для адреса MCP: сначала метаданные ресурса, без них — сам сервер MCP."""
    meta_ads = is_meta_ads_target(url)
    if meta_public and not meta_ads:
        raise OAuthError("unsupported", stage="discovery")
    parts = urlsplit(_https(url))
    origin, path = f"{parts.scheme}://{parts.netloc}", parts.path.rstrip("/")
    well_known = f"{origin}/.well-known/oauth-protected-resource"
    protected = await _metadata(http, list(dict.fromkeys([well_known + path, well_known])))
    resource = protected.get("resource") or ""
    if resource and not (isinstance(resource, str) and _covers(resource, url)):
        raise OAuthError("issuer")
    issuer = _https(next(iter(_strings(protected.get("authorization_servers"))), origin))
    if meta_ads and (issuer.rstrip("/") != META_ADS_ISSUER or resource.rstrip("/") != META_ADS_URL):
        raise OAuthError("issuer")
    base = urlsplit(issuer)
    root, tail = f"{base.scheme}://{base.netloc}", base.path.rstrip("/")
    meta = await _metadata(http, list(dict.fromkeys([
        f"{root}/.well-known/oauth-authorization-server{tail}",
        f"{root}/.well-known/openid-configuration{tail}",
        f"{root}{tail}/.well-known/openid-configuration"])))
    if not meta:
        raise OAuthError("unsupported")
    if str(meta.get("issuer", "")).rstrip("/") != issuer.rstrip("/"):
        raise OAuthError("issuer")
    offered = _strings(meta.get("token_endpoint_auth_methods_supported")) or _METHODS[:1]
    methods = ("none",) if meta_public else _METHODS
    method = next((m for m in methods if m in offered), None)
    if method is None or "S256" not in _strings(meta.get("code_challenge_methods_supported")):
        raise OAuthError("unsupported")
    grants = _REGISTRATION_GRANTS
    if isinstance(advertised := meta.get("grant_types_supported"), list):
        supported = _strings(advertised)
        grants = tuple(grant for grant in _REGISTRATION_GRANTS if grant in supported)
        if "authorization_code" not in grants:
            raise OAuthError("unsupported", stage="discovery")
    scopes = _strings(meta.get("scopes_supported")) or _strings(protected.get("scopes_supported"))
    if meta_ads:
        if not set(META_ADS_READ_SCOPES).issubset(scopes):
            raise OAuthError("unsupported")
        scopes = tuple(scope for scope in META_ADS_SCOPES if scope in scopes)
    return AuthServer(
        issuer=meta["issuer"], authorization_endpoint=_https(meta.get("authorization_endpoint")),
        token_endpoint=_https(meta.get("token_endpoint")),
        registration_endpoint="" if meta_public else _https(meta.get("registration_endpoint")), auth_method=method,
        scopes=scopes,
        resource=resource,
        registration_grants=grants,
        iss_required=meta.get("authorization_response_iss_parameter_supported") is True)


def is_meta_ads_target(url: str) -> bool:
    """Classify the configured endpoint with the same host and path as discovery."""
    try:
        parts = urlsplit(url)
        return (parts.scheme == "https" and parts.hostname == "mcp.facebook.com"
                and parts.path.rstrip("/") == "/ads")
    except ValueError:
        return False


def is_meta_ads(url: str) -> bool:
    """The granted resource must match the canonical Meta Ads audience."""
    return url in (META_ADS_URL, META_ADS_URL + "/")


def meta_scope(scope: object) -> bool:
    """Meta выдала только известные права; public_profile она добавляет к любому входу сама."""
    return (isinstance(scope, str) and bool(granted := set(scope.split()) - {"public_profile"})
            and granted.issubset(META_ADS_SCOPES))


def meta_public_client(server: AuthServer, app_id: str, redirect_uri: str) -> dict[str, Any]:
    """A Meta developer app is a public PKCE client; no DCR or app secret."""
    if (not is_meta_ads(server.resource) or server.issuer.rstrip("/") != META_ADS_ISSUER
            or server.auth_method != "none"
            or not _META_ADS_AUTHORIZE.fullmatch(server.authorization_endpoint)
            or not _META_ADS_TOKEN.fullmatch(server.token_endpoint)):
        raise OAuthError("unsupported", stage="discovery")
    return {"id": app_id, "secret": "", "method": "none", "issuer": server.issuer,
            "redirect_uri": redirect_uri, "expires_at": 0}


async def register_client(http: httpx.AsyncClient, server: AuthServer,
                          redirect_uri: str) -> dict[str, Any]:
    body: dict[str, Any] = {
        "client_name": CLIENT_NAME, "redirect_uris": [redirect_uri],
        "grant_types": list(server.registration_grants), "response_types": ["code"],
        "token_endpoint_auth_method": server.auth_method}
    if server.scopes:
        body["scope"] = " ".join(server.scopes)
    try:
        response = await http.post(server.registration_endpoint, json=body, timeout=TIMEOUT_S)
    except httpx.HTTPError as exc:
        raise OAuthError("unavailable") from exc
    data = _json(response)
    method = data.get("token_endpoint_auth_method") or server.auth_method
    secret, expires = data.get("client_secret") or "", data.get("client_secret_expires_at")
    if response.status_code not in (200, 201):
        temporary = response.status_code >= 500 or response.status_code == 429
        reason = "unavailable" if temporary else "client"
        if server.issuer == META_ADS_ISSUER and response.status_code == 400 \
                and data.get("error") == "invalid_client_metadata":
            reason = "registration_required"
        raise OAuthError(reason, stage="registration", status=response.status_code)
    if not isinstance(data.get("client_id"), str) or method not in _METHODS \
            or (method != "none" and not secret):
        raise OAuthError("client")
    return {"id": data["client_id"], "secret": secret, "method": method, "issuer": server.issuer,
            "redirect_uri": redirect_uri, "expires_at": expires if isinstance(expires, int) else 0}


def client_fits(client: dict[str, Any] | None, server: AuthServer, redirect_uri: str) -> bool:
    """Прежняя регистрация годится, если сервер и адрес возврата те же и срок не вышел."""
    return bool(client) and client["issuer"] == server.issuer \
        and client["redirect_uri"] == redirect_uri \
        and (not client["expires_at"] or client["expires_at"] > time.time() + 900)


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def authorize_url(server: AuthServer, client: dict[str, Any], state: str, verifier: str) -> str:
    params = {"response_type": "code", "client_id": client["id"],
              "redirect_uri": client["redirect_uri"], "state": state,
              "code_challenge": pkce_challenge(verifier), "code_challenge_method": "S256"}
    if server.scopes:
        params["scope"] = " ".join(server.scopes)
    if server.resource:
        params["resource"] = server.resource
    joint = "&" if urlsplit(server.authorization_endpoint).query else "?"
    return server.authorization_endpoint + joint + urlencode(params)


async def _token(http: httpx.AsyncClient, endpoint: str, client: dict[str, Any], resource: str,
                 form: dict[str, str]) -> dict[str, Any]:
    data, auth = dict(form), None
    if client["method"] == "client_secret_basic":
        auth = httpx.BasicAuth(quote(client["id"], safe=""), quote(client["secret"], safe=""))
    else:
        data["client_id"] = client["id"]
        if client["method"] == "client_secret_post":
            data["client_secret"] = client["secret"]
    if resource:
        data["resource"] = resource
    try:
        response = await http.post(endpoint, data=data, auth=auth, timeout=TIMEOUT_S,
                                   headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise OAuthError("unavailable") from exc
    body = _json(response)
    if response.status_code != 200:
        code = body.get("error")
        # без кода OAuth это не отказ в праве, а сбой или заглушка перед сервером
        if response.status_code == 429 or response.status_code >= 500 \
                or not isinstance(code, str) or code in _TEMPORARY:
            raise OAuthError("unavailable")
        raise OAuthError("client" if code == "invalid_client" else "rejected")
    if not isinstance(body.get("access_token"), str) or not body["access_token"] \
            or str(body.get("token_type", "")).lower() != "bearer":
        raise OAuthError("unavailable")
    return body


def _granted(body: dict[str, Any], old: dict[str, Any]) -> dict[str, Any]:
    now, ttl = int(time.time()), body.get("expires_in")
    ttl = int(ttl) if isinstance(ttl, int | float) and ttl > 0 else 0
    scope = body.get("scope") or old.get("scope", "")
    if is_meta_ads(old["resource"]):
        scope = body.get("scope", old.get("scope"))
        if not meta_scope(scope):
            raise OAuthError("scope", stage="token")
    return {**old, "access": body["access_token"],
            "refresh": body.get("refresh_token") or old.get("refresh", ""),
            "scope": scope, "issued_at": now,
            "renew_at": now + max(ttl - EARLY_S, ttl // 2) if ttl else 0}


async def exchange_code(http: httpx.AsyncClient, server: AuthServer, client: dict[str, Any],
                        code: str, verifier: str) -> dict[str, Any]:
    """Грант для хранения: токены и всё, что нужно для их обновления без метаданных."""
    body = await _token(http, server.token_endpoint, client, server.resource, {
        "grant_type": "authorization_code", "code": code, "code_verifier": verifier,
        "redirect_uri": client["redirect_uri"]})
    return _granted(body, {"token_endpoint": server.token_endpoint, "resource": server.resource,
                           "client": client, "scope": " ".join(server.scopes)})


async def refresh_grant(http: httpx.AsyncClient, grant: dict[str, Any]) -> dict[str, Any]:
    if not grant.get("refresh"):
        raise OAuthError("rejected")
    body = await _token(http, grant["token_endpoint"], grant["client"], grant["resource"],
                        {"grant_type": "refresh_token", "refresh_token": grant["refresh"]})
    return _granted(body, grant)
