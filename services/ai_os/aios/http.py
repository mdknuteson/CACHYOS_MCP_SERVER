"""The only HTTP client. Auth profiles, retries, timeouts, SSRF guard."""
from __future__ import annotations

import ipaddress
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from enum import Enum
from typing import Any

from aios import config, secrets
from aios.errors import UpstreamError


class Auth(Enum):
    NONE = "none"
    BRIDGE = "bridge"
    SERVICE = "service"
    BULLETIN = "bulletin"


def _header(auth: Auth) -> dict[str, str]:
    if auth is Auth.BRIDGE:
        tok = secrets.token_from_file(config.BRIDGE_TOKEN_FILE)
    elif auth is Auth.SERVICE:
        tok = secrets.get("AIOS_SERVICE_TOKEN")
    elif auth is Auth.BULLETIN:
        tok = secrets.token_from_file(config.BULLETIN_TOKEN_FILE)
    else:
        tok = ""
    return {"Authorization": f"Bearer {tok}"} if tok else {}


def _is_private(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_loopback or ip.is_link_local or ip.is_private:
            return True
    return False


def guard_url(url: str, *, allow_private: bool = False) -> None:
    p = urllib.parse.urlparse(url)
    if p.scheme not in ("http", "https") or not p.netloc:
        raise UpstreamError(f"not an http(s) URL: {url!r}")
    if not allow_private and _is_private(p.hostname or ""):
        raise UpstreamError(f"private address blocked: {p.hostname}")


def request(
    method: str,
    url: str,
    *,
    auth: Auth = Auth.NONE,
    body: dict[str, Any] | None = None,
    timeout: float = config.HANDLER_TIMEOUT,
    retries: int = 1,
) -> Any:
    headers = {"Accept": "application/json", **_header(auth)}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")

    last: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            if exc.code < 500 or attempt == retries:
                try:
                    return json.loads(raw)
                except ValueError:
                    raise UpstreamError(f"HTTP {exc.code}: {raw[:300]}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last = exc
            if attempt == retries:
                raise UpstreamError(f"{url} unreachable: {exc}") from exc
    raise UpstreamError(str(last))
