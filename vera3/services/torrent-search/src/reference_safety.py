"""Validate source references without fetching or constructing download links."""
from __future__ import annotations

import re
from ipaddress import ip_address
from urllib.parse import parse_qs, urlsplit


def public_url(value: str, *, tracker: bool = False) -> bool:
    try:
        uri = urlsplit(value)
        host = (uri.hostname or "").rstrip(".")
        port = uri.port
        schemes = {"https", "http", "udp"} if tracker else {"https"}
        if (uri.scheme not in schemes or uri.username or uri.password or uri.fragment
                or uri.query or (not tracker and port not in (None, 443)) or "." not in host
                or host.endswith((".local", ".internal", ".localhost"))):
            return False
        try:
            return ip_address(host).is_global
        except ValueError:
            return bool(re.fullmatch(
                r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}", host, re.I,
            ))
    except ValueError:
        return False


def download_reference(row: dict) -> dict[str, str | None]:
    references: dict[str, str | None] = {"magnet_uri": None, "torrent_url": None}
    for key in references:
        value = row.get(key)
        if (not isinstance(value, str)
                or any(c.isspace() or ord(c) < 32 for c in value)):
            continue
        try:
            uri = urlsplit(value)
            if key == "magnet_uri":
                hashes = parse_qs(uri.query).get("xt", [])
                valid = (uri.scheme == "magnet" and not uri.netloc and not uri.path
                         and not uri.fragment and len(hashes) == 1 and bool(
                             re.fullmatch(r"urn:btih:(?:[0-9a-f]{40}|[a-z2-7]{32})", hashes[0], re.I)))
                valid = valid and set(parse_qs(uri.query)) <= {"xt", "dn", "tr"}
                valid = valid and not any(re.search(
                    r"(?:password|secret|token|api[_-]?key|bearer)[=: %]", name, re.I,
                ) for name in parse_qs(uri.query).get("dn", []))
                valid = valid and all(
                    public_url(url, tracker=True)
                    for url in parse_qs(uri.query).get("tr", [])
                )
            else:
                valid = public_url(value) and uri.path.endswith(".torrent") and not uri.query
        except ValueError:
            continue
        if valid:
            references[key] = value
    return references

