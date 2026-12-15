# AI_OS MCP Restructure — Work Order

**To:** Gemini, agent with write access to `/mnt/nvme-fast/CACHYOS_MCP_SERVER`
**From:** operator
**Status:** authoritative. Supersedes any earlier draft.

You are performing an ordered refactor of the MCP server in this repository. Everything is described in prose and complete file bodies. No unified diffs. Read a phase, do it, verify it, commit it, report, stop. Wait for the next phase.

End state: a package at `services/ai_os/aios/` with domain modules, a tool registry, a router control layer, and two transports. `aios_mcp.py` and `aios_mcp_lib.py` are deleted.

---

## 1. Preflight

Before your first write, run all four and paste the output into your report.

```
pwd
git rev-parse --show-toplevel
git rev-parse --abbrev-ref HEAD
git status --porcelain
```

Required answers: toplevel `/mnt/nvme-fast/CACHYOS_MCP_SERVER`, branch `refactor/aios-package`, empty status. If the toplevel is `/srv/aicockpit/repo` you are in the live tree — stop.

Also confirm and report:

```
git remote -v
```

`origin` must point at `github.com/mdknuteson/CACHYOS_MCP_SERVER.git` and a `cachyos` remote must exist. If `cachyos` is absent, add it and stop:

```
git remote add cachyos ssh://cachyos/srv/aicockpit/git/CACHYOS_MCP_SERVER.git
```

Check exec bits match the index:

```
git config core.fileMode true
git ls-files -s | awk '$1=="100755"{print $4}' | xargs -r chmod +x
git status --porcelain
```

Check the service user can import the tree:

```
sudo -u aicockpit -i python -m pytest -q --collect-only 2>&1 | tail -3
```

## 2. Ground rules

These override anything below them on conflict.

1. **Branch.** `refactor/aios-package` only.
2. **Remotes.** Push to `origin`. Never `git push cachyos` — it auto-deploys to the tree 24 live services execute from. Live pushes go through `bin/aios-push-live` on `main` only.
3. **Do not clobber `bin/aios-deploy`.** It already implements `check` and `apply` for systemd symlinks and HTTP probes. The branch guard is a separate script, `bin/aios-push-live`.
4. **Secrets are read-only.** No writes under `/etc/aios/`, `~/.config/aios/`, or any `.env`.
5. **Tool names and `inputSchema` stay byte-identical** until phase 5. If a schema must change, stop and say why.
6. **No new dependencies.** Standard library plus `manifests/requirements-*.txt`.
7. **Do not reformat files you were not asked to edit.**
8. **One commit per phase**, message given in the phase.
9. **When the letter is silent, take the smaller change.** No invented abstractions, no speculative type stubs.
10. **When blocked, stop and ask.** A blocked phase reported accurately beats a guessed phase that compiles.
11. **LF only.** `.gitattributes` enforces it; do not fight it.
12. **`services/ai_os/systemd/` is a duplicate tree.** Leave it until phase 5.

## 3. Roots

Three roots exist. Know which is which.

| Root | Role | Writable |
|---|---|---|
| `/mnt/nvme-fast/CACHYOS_MCP_SERVER` | your clone, `config.REPO` | yes |
| `/home/mknuteson/AI_OS` | legacy modules, `config.LEGACY_ROOT` | **read-only** |
| `/srv/aicockpit/repo` | live tree, deployed from `cachyos` | not from here |

Legacy imports go on `sys.path` with **`append`, never `insert(0, ...)`**. Today `aios_mcp.py` uses `insert(0, ...)`, so `/home/mknuteson/AI_OS` shadows the new package and a port can appear to succeed while importing the old code. `assert_roots()` exists to make that loud.

## 4. Style

Match the house style: `"""One line. Why it exists."""` docstrings, `from __future__ import annotations`, full hints on public functions, no classes where a function does, `snake_case`, `aios_` prefix retained on tool and service names.

Raise `ValidationError` rather than returning `{"ok": False}`. Prefer one function with an `action=` parameter over three near-copies.

---

## 5. Phase 0 — Harness and gate

Create `tests/conftest.py`:

```python
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "ai_os"))

SNAP = Path(__file__).parent / "snapshots" / "tools.json"


def pytest_configure(config):
    SNAP.parent.mkdir(exist_ok=True)
    if not SNAP.exists():
        SNAP.write_text(json.dumps({}, indent=2), encoding="utf-8")
```

Create `tests/test_registry.py`:

```python
import json
from pathlib import Path

import pytest

from aios.errors import ValidationError
from aios.mcp import registry, validate

SNAP = Path(__file__).parent / "snapshots" / "tools.json"


def test_every_schema_has_handler():
    for name, tool in registry.REGISTRY.items():
        assert callable(tool.fn), name


def test_schemas_match_snapshot():
    snap = json.loads(SNAP.read_text(encoding="utf-8"))
    if not snap:
        pytest.skip("snapshot empty")
    current = {t["name"]: t["inputSchema"] for t in registry.listing()}
    assert current == snap


def test_rejects_unknown_args():
    with pytest.raises(ValidationError):
        validate.check({"properties": {}, "additionalProperties": False}, {"nope": 1})


def test_rejects_missing_required():
    with pytest.raises(ValidationError):
        validate.check({"properties": {"q": {"type": "string"}}, "required": ["q"]}, {})


def test_clamps_maximum():
    schema = {"properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 10}}}
    assert validate.check(schema, {"limit": 99})["limit"] == 10


def test_coerces_string_int():
    schema = {"properties": {"limit": {"type": "integer"}}}
    assert validate.check(schema, {"limit": "5"})["limit"] == 5


def test_rejects_bad_enum():
    schema = {"properties": {"k": {"type": "string", "enum": ["a", "b"]}}}
    with pytest.raises(ValidationError):
        validate.check(schema, {"k": "c"})
```

Create `tests/test_router.py`:

```python
import pytest

from aios.errors import BudgetError, ValidationError
from aios.router import policy
from aios.router.catalog import CATALOG


def test_auto_resolves():
    assert policy.resolve("auto")


def test_unknown_route():
    with pytest.raises(ValidationError):
        policy.resolve("nope")


def test_vision_capability():
    assert all("vision" in p.tags for p in policy.resolve("vision-venice"))


def test_local_only():
    chain = policy.resolve("auto", allow_paid=False)
    assert chain and all(p.local for p in chain)


def test_budget_error():
    with pytest.raises(BudgetError):
        policy.resolve("vision-venice", allow_paid=False)


def test_config_is_source_of_truth():
    assert "grok-fast" in CATALOG.route_names
    assert CATALOG.providers["local-llama"].local
```

Create `.github/workflows/ci.yml`:

```yaml
name: ci
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - run: pip install pytest ruff
      - run: ruff check services/ai_os/aios tests
      - run: pytest -q
```

Create `bin/aios-push-live`, then `chmod +x` it:

```bash
#!/usr/bin/env bash
set -euo pipefail
branch=$(git rev-parse --abbrev-ref HEAD)
[ "$branch" = main ] || { echo "refusing: on $branch, not main" >&2; exit 1; }
exec git push cachyos main
```

**Accept:** `pytest -q` runs; snapshot test skips; the rest pass; `ruff check` clean.

**Commit:** `chore: phase 0 - test harness, schema snapshot, CI gate`

---

## 6. Phase 1 — Foundations

Create `services/ai_os/aios/__init__.py`:

```python
"""AI_OS service package. Entry points live in aios/mcp/."""
from __future__ import annotations

import sys
from pathlib import Path

__version__ = "3.0.0"

_LEGACY = Path("/home/mknuteson/AI_OS")
if _LEGACY.is_dir() and str(_LEGACY) not in sys.path:
    sys.path.append(str(_LEGACY))


def assert_roots() -> None:
    """Fail loudly if a legacy module resolves outside the legacy root."""
    import os

    legacy = Path(os.environ.get("AIOS_LEGACY_ROOT", _LEGACY)).resolve()
    for mod in ("aios_memory", "aios_rag"):
        try:
            origin = Path(__import__(mod).__file__).resolve()
        except ImportError:
            continue
        if legacy not in origin.parents:
            raise RuntimeError(f"{mod} resolved outside {legacy}: {origin}")
```

Create `aios/errors.py`:

```python
"""Typed failures. Tools raise these; the transport maps them to JSON-RPC."""
from __future__ import annotations


class AiosError(Exception):
    code = -32603

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


class ValidationError(AiosError):
    """Caller supplied bad arguments."""
    code = -32602


class NotFound(AiosError):
    code = -32602


class UpstreamError(AiosError):
    """A loopback service or provider failed."""
    code = -32603


class BudgetError(AiosError):
    """Paid route required but disallowed."""
    code = -32603
```

Create `aios/config.py`:

```python
"""Every path, env var, and limit. Nothing else declares constants."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[3]
SERVICE_DIR = Path(__file__).resolve().parents[1]
LEGACY_ROOT = Path(os.environ.get("AIOS_LEGACY_ROOT", "/home/mknuteson/AI_OS"))
DATA = Path(os.environ.get("AIOS_DATA", "/srv/aicockpit/data"))
SCRATCH = Path(os.environ.get("AIOS_SCRATCH", "/mnt/nvme-fast/scratch"))

SECRETS_FILE = Path(os.environ.get("AIOS_SECRETS", "/etc/aios/secrets.env"))
MCP_TOKEN_ENV = "AIOS_MCP_TOKEN"
MCP_ORIGINS_ENV = "AIOS_MCP_ORIGINS"

ROUTER_API = os.environ.get("AIOS_ROUTER_URL", "http://127.0.0.1:8099").rstrip("/")
ROUTER_CONFIG = Path(os.environ.get("AIOS_ROUTER_CONFIG", SERVICE_DIR / "router_config.json"))
BRIDGE_API = "http://127.0.0.1:8105"
BROWSER_API = "http://127.0.0.1:8108"
COCKPIT_API = "http://127.0.0.1:8100"
OPS_AGENT_API = os.environ.get("AIOS_OPS_AGENT_URL", "http://127.0.0.1:8119").rstrip("/")
BULLETIN_API = os.environ.get("AGY_CONSOLE_BASE", "http://127.0.0.1:8110").rstrip("/")

# DB moved from /home/mknuteson/AI_OS/aios_memory.db during the /srv split.
MEMORY_DB = DATA / "db" / "aios_memory.db"
WATCHDOG_STATE = SCRATCH / "watchdog_state.json"
LATEST_BRIEFING = SCRATCH / "latest_briefing.json"
CALIBRATION_FILE = SCRATCH / "mesh_calibration.json"
BRIDGE_TOKEN_FILE = SCRATCH / ".aios_bridge_token"
BULLETIN_TOKEN_FILE = Path.home() / ".config" / "antigravity-web-console" / "token"

MAX_BODY_BYTES = 8_000_000
MAX_CONCURRENCY = 32
HANDLER_TIMEOUT = 30.0
SESSION_TTL = 3600.0
MAX_SESSIONS = 256
SUPPORTED_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_VERSION = "2025-03-26"


def read_json(path: Path, default: Any = None) -> Any:
    """Best-effort read. Absent or malformed -> default."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
```

Create `aios/secrets.py`:

```python
"""One accessor for the secrets file. TTL plus mtime invalidation."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from aios import config

_LOCK = threading.Lock()
_CACHE: dict[str, str] = {}
_STAMP: tuple[float, int] | None = None
_TTL = 60.0


def _stamp(path: Path) -> tuple[float, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (time.monotonic(), st.st_mtime_ns)


def _load() -> dict[str, str]:
    global _CACHE, _STAMP
    with _LOCK:
        now = _stamp(config.SECRETS_FILE)
        if _STAMP and now and _STAMP[1] == now[1] and now[0] - _STAMP[0] < _TTL:
            return _CACHE
        data: dict[str, str] = {}
        try:
            for line in config.SECRETS_FILE.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    data[k.strip()] = v.strip().strip("'\"")
        except OSError:
            pass
        _CACHE, _STAMP = data, now
        return data


def get(key: str, default: str = "") -> str:
    return os.environ.get(key, "").strip() or _load().get(key, "").strip() or default


def token_from_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
```

Create `aios/http.py`:

```python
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
```

**Accept:** `cd services/ai_os && python -c "from aios import config, errors, http, secrets; print(config.REPO)"` prints the repo root. `pytest -q` still passes.

**Commit:** `refactor: phase 1 - config, errors, secrets, http client`

---

## 7. Phase 2 — Router control

Create `aios/router/__init__.py`:

```python
from aios.router.catalog import CATALOG, Provider
from aios.router.policy import resolve

__all__ = ["CATALOG", "Provider", "resolve"]
```

Create `aios/router/catalog.py`:

```python
"""Route catalog derived from router_config.json.

The config already encodes capability (provider tags) and fallback (route
chains). Nothing here is maintained twice.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cached_property

from aios import config
from aios.errors import NotFound


@dataclass(frozen=True)
class Provider:
    name: str
    kind: str
    base_url: str
    model: str
    api_key_env: str
    local: bool
    priority: int
    tags: frozenset[str]


class Catalog:
    def __init__(self, raw: dict) -> None:
        self.providers = {
            p["name"]: Provider(
                name=p["name"], kind=p["kind"], base_url=p["base_url"],
                model=p["model"], api_key_env=p.get("api_key_env", ""),
                local=bool(p.get("local")), priority=int(p.get("priority", 999)),
                tags=frozenset(p.get("tags", [])),
            )
            for p in raw.get("providers", [])
        }
        self.routes: dict[str, tuple[str, ...]] = {
            k: tuple(v) for k, v in raw.get("routes", {}).items()
        }

    @cached_property
    def route_names(self) -> frozenset[str]:
        return frozenset(self.routes)

    def chain(self, route: str) -> tuple[Provider, ...]:
        if route not in self.routes:
            raise NotFound(f"unknown route: {route}")
        return tuple(self.providers[n] for n in self.routes[route] if n in self.providers)

    def capabilities(self, route: str) -> frozenset[str]:
        return frozenset().union(*(p.tags for p in self.chain(route)))


def load(path=config.ROUTER_CONFIG) -> Catalog:
    try:
        return Catalog(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise NotFound(f"router config unreadable: {path} ({exc})") from exc


CATALOG = load()
```

Create `aios/router/policy.py`:

```python
"""Resolution: requested route -> concrete provider order."""
from __future__ import annotations

from aios.errors import BudgetError, ValidationError
from aios.router.catalog import CATALOG, Provider


def resolve(requested: str, need: frozenset[str] = frozenset(), *,
            allow_paid: bool = True) -> tuple[Provider, ...]:
    """Ordered providers for a call. 'auto' defers to the config's own chain."""
    route = (requested or "auto").strip().lower()
    if route != "auto" and route not in CATALOG.route_names:
        raise ValidationError(
            f"unknown route {route!r}; try auto or {sorted(CATALOG.route_names)[:6]}"
        )
    if not CATALOG.capabilities(route) >= need:
        raise ValidationError(f"route {route!r} lacks capability {sorted(need)}")
    chain = CATALOG.chain(route)
    if not allow_paid:
        chain = tuple(p for p in chain if p.local)
    if not chain:
        raise BudgetError(f"route {route!r} has no local provider")
    return chain


def first(requested: str, need: frozenset[str] = frozenset(), **kw) -> Provider:
    return resolve(requested, need, **kw)[0]
```

Create `aios/router/client.py`:

```python
"""Typed calls to the local router. Walks the resolved chain."""
from __future__ import annotations

import time
from typing import Any

from aios import config, http
from aios.errors import UpstreamError
from aios.router import policy, telemetry


def health() -> dict[str, Any]:
    return http.request("GET", f"{config.ROUTER_API}/health", timeout=4.0)


def chat(route: str, messages: list[dict[str, str]], *,
         max_tokens: int = 1024, need: frozenset[str] = frozenset(),
         allow_paid: bool = True, timeout: float = 120.0) -> dict[str, Any]:
    attempts: list[str] = []
    for provider in policy.resolve(route, need, allow_paid=allow_paid):
        started = time.monotonic()
        try:
            out = http.request(
                "POST", f"{config.ROUTER_API}/v1/chat/completions",
                body={"provider": provider.name, "messages": messages,
                      "max_tokens": max_tokens},
                timeout=timeout, retries=0,
            )
            telemetry.record(provider.name, True, time.monotonic() - started)
            return out
        except UpstreamError as exc:
            telemetry.record(provider.name, False, time.monotonic() - started)
            attempts.append(f"{provider.name}: {exc}")
    raise UpstreamError("all providers failed: " + "; ".join(attempts))
```

Create `aios/router/telemetry.py`:

```python
"""In-process per-route counters."""
from __future__ import annotations

import threading
from typing import Any

_LOCK = threading.Lock()
_STATS: dict[str, dict[str, float]] = {}


def record(route: str, ok: bool, seconds: float) -> None:
    with _LOCK:
        row = _STATS.setdefault(route, {"attempts": 0, "failures": 0, "seconds": 0.0})
        row["attempts"] += 1
        row["seconds"] += seconds
        if not ok:
            row["failures"] += 1


def snapshot() -> dict[str, Any]:
    with _LOCK:
        return {k: dict(v) for k, v in _STATS.items()}
```

**Accept:** six router tests pass. `ruff check` clean. Report any tag you had to add to `router_config.json`.

**Commit:** `refactor: phase 2 - router catalog, policy, client, telemetry`

---

## 8. Phase 3 — Registry and domain port

Create `aios/mcp/__init__.py` (empty).

Create `aios/mcp/registry.py`:

```python
"""Tool registry. Schema and handler colocated; drift is impossible."""
from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, Callable, Literal

from aios.errors import ValidationError

Cost = Literal["free", "local", "paid"]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    fn: Callable[..., Any]
    scopes: frozenset[str]
    cost: Cost
    timeout: float


REGISTRY: dict[str, Tool] = {}


def _check(schema: dict[str, Any], fn: Callable[..., Any]) -> None:
    params = set(inspect.signature(fn).parameters)
    allowed = set(schema.get("properties", {}))
    for name in schema.get("required", []):
        if name not in allowed:
            raise RuntimeError(f"{fn.__name__}: required {name!r} absent from schema")
        if name not in params:
            raise RuntimeError(f"{fn.__name__}: required {name!r} absent from signature")
    for name in allowed:
        if name not in params:
            raise RuntimeError(f"{fn.__name__}: schema arg {name!r} absent from signature")


def tool(*, name: str, description: str, schema: dict[str, Any],
         scopes: frozenset[str] = frozenset(), cost: Cost = "free",
         timeout: float = 60.0) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        if name in REGISTRY:
            raise RuntimeError(f"duplicate tool: {name}")
        _check(schema, fn)
        REGISTRY[name] = Tool(name, description, schema, fn, scopes, cost, timeout)
        return fn
    return register


def listing() -> list[dict[str, Any]]:
    return [{"name": t.name, "description": t.description, "inputSchema": t.schema}
            for t in REGISTRY.values()]


def dispatch(name: str, args: dict[str, Any]) -> Any:
    t = REGISTRY.get(name)
    if t is None:
        raise ValidationError(f"unknown tool: {name}")
    return t.fn(**args)
```

Create `aios/mcp/validate.py`:

```python
"""inputSchema enforcement. Every schema already says additionalProperties: false."""
from __future__ import annotations

from typing import Any

from aios.errors import ValidationError


def check(schema: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    props = schema.get("properties", {})
    for key in schema.get("required", []):
        if key not in args:
            raise ValidationError(f"missing required argument: {key}")
    if schema.get("additionalProperties") is False:
        extra = set(args) - set(props)
        if extra:
            raise ValidationError(f"unknown arguments: {sorted(extra)}")
    out = dict(args)
    for key, value in out.items():
        spec = props.get(key) or {}
        if "enum" in spec and value not in spec["enum"]:
            raise ValidationError(f"{key} must be one of {spec['enum']}")
        kind = spec.get("type")
        try:
            if kind == "integer" and not isinstance(value, bool):
                out[key] = int(value)
            elif kind == "number":
                out[key] = float(value)
            elif kind == "boolean" and isinstance(value, str):
                out[key] = value.lower() in ("1", "true", "yes")
            elif kind == "string":
                out[key] = str(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"{key} is not a valid {kind}") from exc
        if kind in ("integer", "number"):
            if "minimum" in spec and out[key] < spec["minimum"]:
                out[key] = spec["minimum"]
            if "maximum" in spec and out[key] > spec["maximum"]:
                out[key] = spec["maximum"]
    return out
```

Create `aios/mcp/server.py`:

```python
"""JSON-RPC dispatch. No tool knowledge."""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from aios import config
from aios.errors import AiosError, ValidationError
from aios.mcp import registry, validate


def handle_rpc(msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if req_id is None:
        return None

    if method == "initialize":
        asked = str(params.get("protocolVersion") or config.DEFAULT_VERSION)
        agreed = asked if asked in config.SUPPORTED_VERSIONS else config.DEFAULT_VERSION
        return {"jsonrpc": "2.0", "id": req_id, "result": {
            "protocolVersion": agreed,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "aios-mcp", "version": "3.0.0"},
        }}

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": registry.listing()}}

    if method == "tools/call":
        name = str(params.get("name") or "")
        tool = registry.REGISTRY.get(name)
        if tool is None:
            return {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {name}"}}
        try:
            args = validate.check(tool.schema, params.get("arguments") or {})
            out = registry.dispatch(name, args)
            return {"jsonrpc": "2.0", "id": req_id, "result": {
                "content": [{"type": "text",
                             "text": json.dumps(out, indent=2, ensure_ascii=False)}],
                "isError": False,
            }}
        except AiosError as exc:
            return {"jsonrpc": "2.0", "id": req_id, "result": {
                "content": [{"type": "text",
                             "text": json.dumps({"ok": False, "error": exc.message})}],
                "isError": True,
            }}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "result": {
                "content": [{"type": "text",
                             "text": json.dumps({"ok": False, "error": str(exc)})}],
                "isError": True,
            }}

    return {"jsonrpc": "2.0", "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS MCP server")
    p.add_argument("--http", action="store_true")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8109)
    args = p.parse_args()
    if args.http:
        from aios.mcp.transport_http import run
        return run(args.host, args.port)
    from aios.mcp.transport_stdio import run
    return run()


if __name__ == "__main__":
    sys.exit(main())
```

### The port

Port `aios_mcp_lib.py` into `aios/domains/` **one module at a time, in this order**. Each module owns exactly these tools:

| Module | Tools |
|---|---|
| `health.py` | `aios_os_health` |
| `memory.py` | `aios_memory_query`, `aios_memory_remember` |
| `rag.py` | `aios_rag_search`, `aios_rag_ask` |
| `briefing.py` | `aios_briefing_latest` |
| `research.py` | `aios_research_ingest` |
| `browser.py` | `aios_browser_fetch`, `aios_browser_state` |
| `session.py` | `aios_session_boot`, `aios_mesh_compute` |
| `grok.py` | `aios_grok_history_search`, `aios_grok_thread_read`, `aios_grok_personal_chat`, `aios_grok_stones`, `aios_grok_jobs`, `aios_grok_avatar` |
| `media.py` | `aios_grok_media`, `venice_image_generate` |
| `bulletin.py` | `aios_bulletin_list`, `aios_bulletin_post`, `aios_bulletin_update` |
| `midi.py` | `aios_wireless_midi` |
| `home.py` | `aios_home_orchestrator` |
| `ops.py` | `aios_backchannel_state`, `aios_backchannel_snapshot`, `aios_backchannel_exec`, `aios_backchannel_history` |
| `cloud.py` | `aios_cloud_status`, `aios_cloud_search`, `aios_cloud_list`, `aios_cloud_photos`, `aios_cloud_read_text`, `aios_cloud_pull`, `aios_cloud_send_to_studio`, `aios_cloud_vision_describe`, `aios_cloud_cross_copy` |
| `stash.py` | `stash_health`, `stash_stats`, `stash_find_scenes`, `stash_taste_rank` |
| `overhaul.py` | `overhaul_mind_boot`, `overhaul_stack_status`, `overhaul_aios_health`, `overhaul_console_health` |

45 total. For each module: move the implementation, replace route enums with `policy.resolve`, replace every urllib wrapper with `http.request`, replace duplicated constants with `config`, decorate the public entry with `@tool` copying the schema verbatim from `TOOLS` in `aios_mcp.py`, then delete the old function from `aios_mcp.py`.

Collapse these as you go:

- `cloud_pull`, `cloud_send_to_studio`, `cloud_vision_describe` become one private `_dispatch(action, **kw)` plus three thin wrappers.
- `venice_image_generate` becomes a call into `media` with `backend="venice"`, `uncensored=True`.
- `_svc_token` and `_backchannel_token` become `secrets.get("AIOS_SERVICE_TOKEN")`.
- `_read_json_safe` becomes `config.read_json`.
- `_load_cloud_module` gains `functools.lru_cache`.
- The eight in-function `import aios_cloud_hub` become one module-level import.
- `_load_bridge_token` gains `functools.lru_cache`.
- `browser_fetch` calls `http.guard_url` before fetching.

When all 45 are registered, write the snapshot:

```
python -c "import json,pathlib;from aios.mcp import registry;pathlib.Path('tests/snapshots/tools.json').write_text(json.dumps({t['name']:t['inputSchema'] for t in registry.listing()},indent=2))"
```

**Accept:** `len(REGISTRY) == 45`, snapshot test passes, `ruff check` clean, `python -m aios.mcp.server --help` works.

**Commit:** `refactor: phase 3 - tool registry, port domains`

---

## 9. Phase 4 — Hardened transport

Create `aios/mcp/transport_stdio.py`:

```python
"""Stdio transport."""
from __future__ import annotations

import json
import sys

from aios.mcp.server import handle_rpc


def run() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError as exc:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": None, "error":
                                         {"code": -32700, "message": str(exc)}}) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_rpc(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0
```

Create `aios/mcp/transport_http.py`:

```python
"""Streamable HTTP transport: auth, origin, sessions, body limits, concurrency."""
from __future__ import annotations

import hmac
import json
import secrets as _secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from aios import config
from aios.mcp import registry
from aios.mcp.server import handle_rpc

_SESSIONS: dict[str, float] = {}
_SESS_LOCK = threading.Lock()
_GATE = threading.BoundedSemaphore(config.MAX_CONCURRENCY)


def _prune() -> None:
    cutoff = time.time() - config.SESSION_TTL
    with _SESS_LOCK:
        for sid in [s for s, t in _SESSIONS.items() if t < cutoff]:
            _SESSIONS.pop(sid, None)


def _token() -> str:
    import os
    return os.environ.get(config.MCP_TOKEN_ENV, "").strip()


def _origins() -> set[str]:
    import os
    return {o.strip() for o in os.environ.get(config.MCP_ORIGINS_ENV, "").split(",") if o.strip()}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = config.HANDLER_TIMEOUT

    # ---- plumbing ----
    def _send(self, code: int, obj: Any = None, headers: dict[str, str] | None = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode() if obj is not None else b""
        self.send_response(code)
        if obj is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _authorized(self) -> bool:
        tok = _token()
        if not tok:
            return True
        hdr = self.headers.get("Authorization") or ""
        return hdr.startswith("Bearer ") and hmac.compare_digest(hdr[7:].strip(), tok)

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        if origin in _origins():
            return True
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        return urllib.parse.urlparse(origin).hostname == host

    def _read_body(self) -> tuple[bytes, bool]:
        limit = config.MAX_BODY_BYTES
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            out = bytearray()
            while True:
                line = self.rfile.readline(64).strip()
                if not line:
                    break
                size = int(line.split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline(2)
                    break
                out += self.rfile.read(size)
                self.rfile.read(2)
                if len(out) > limit:
                    return bytes(out[:limit]), False
            return bytes(out), True
        try:
            ln = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            ln = 0
        if ln > limit:
            self.rfile.read(limit)
            return bytes(limit), False
        return self.rfile.read(ln), True

    def _session(self) -> str | None:
        sid = self.headers.get("Mcp-Session-Id")
        if not sid:
            return None
        with _SESS_LOCK:
            return sid if sid in _SESSIONS else None

    # ---- verbs ----
    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"status": "ok", "service": "aios-mcp", "version": "3.0.0",
                             "tools": len(registry.REGISTRY)})
            return
        self._send(404, {"error": "not found"})

    def do_DELETE(self):
        if self.path != "/mcp":
            self._send(404, {"error": "not found"})
            return
        sid = self.headers.get("Mcp-Session-Id")
        with _SESS_LOCK:
            if sid and sid not in _SESSIONS:
                self._send(404, {"error": "unknown session"})
                return
            _SESSIONS.pop(sid or "", None)
        self._send(204)

    def do_POST(self):
        if self.path != "/mcp":
            self._send(404, {"error": "not found"})
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"}, {"Connection": "close"})
            return
        if not self._origin_ok():
            self._send(403, {"error": "bad origin"}, {"Connection": "close"})
            return
        if not _GATE.acquire(blocking=False):
            self._send(503, {"error": "busy"}, {"Connection": "close"})
            return
        try:
            raw, complete = self._read_body()
            if not complete:
                self._send(413, {"error": "body too large"}, {"Connection": "close"})
                return
            try:
                msg = json.loads(raw)
            except ValueError as exc:
                self._send(400, {"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32700, "message": str(exc)}})
                return

            extra: dict[str, str] = {}
            if isinstance(msg, dict) and msg.get("method") == "initialize":
                _prune()
                sid = _secrets.token_urlsafe(24)
                with _SESS_LOCK:
                    _SESSIONS[sid] = time.time()
                extra["Mcp-Session-Id"] = sid

            if isinstance(msg, list):
                replies = [r for r in (handle_rpc(m) for m in msg if isinstance(m, dict)) if r]
                self._send(200 if replies else 202, replies or None, extra)
                return
            resp = handle_rpc(msg)
            self._send(202 if resp is None else 200, resp, extra)
        finally:
            _GATE.release()

    def log_message(self, *a):
        pass


def run(host: str, port: int) -> int:
    print(f"[aios-mcp] http://{host}:{port}/mcp ({len(registry.REGISTRY)} tools)", flush=True)
    ThreadingHTTPServer((host, port), Handler).serve_forever()
    return 0
```

Create `tests/test_transport.py`:

```python
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest

from aios.mcp import transport_http


@pytest.fixture()
def server(monkeypatch):
    monkeypatch.setenv("AIOS_MCP_TOKEN", "t0ken")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    threading.Thread(
        target=transport_http.run, args=("127.0.0.1", port), daemon=True
    ).start()
    for _ in range(50):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1)
            break
        except OSError:
            time.sleep(0.1)
    yield port


def _post(port, body, headers=None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/mcp", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.headers


def test_401_without_token(server):
    assert _post(server, {})[0] == 401


def test_200_with_token(server):
    code, _ = _post(server, {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                    {"Authorization": "Bearer t0ken"})
    assert code == 200


def test_session_header_on_initialize(server):
    _, headers = _post(server, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                "params": {}}, {"Authorization": "Bearer t0ken"})
    assert headers.get("Mcp-Session-Id")


def test_bad_origin_403(server):
    code, _ = _post(server, {}, {"Authorization": "Bearer t0ken",
                                 "Origin": "https://evil.example"})
    assert code == 403


def test_large_body_413(server):
    code, _ = _post(server, {"pad": "x" * 9_000_000}, {"Authorization": "Bearer t0ken"})
    assert code == 413
```

Then update the three callers, in prose:

- `control/cachyos_mcp_ctl.py`: add `"Authorization": f"Bearer {os.environ['AIOS_MCP_TOKEN']}"` to the headers dict in `mcp_request_http`, and inside the remote one-liner in `mcp_request_via_ssh`.
- `services/mcp_bridge/bridge.py`: compare with `hmac.compare_digest`, change the call route from `@app.get` to `@app.post`, and hold one `ClientSession` behind an `asyncio.Lock` instead of opening one per request.
- `systemd/system/aios-mcp.service`: change `ExecStart` to `/srv/aicockpit/venvs/compute/bin/python -m aios.mcp.server --http --host 0.0.0.0 --port 8109`.

**Accept:** `pytest -q tests/test_transport.py` all pass. Then manually, with the service restarted, `curl -s -o /dev/null -w '%{http_code}' -X POST localhost:8109/mcp -d '{}'` returns 401.

**Commit:** `refactor: phase 4 - hardened http transport`

---

## 10. Phase 5 — Delete the old shape

Delete `services/ai_os/aios_mcp.py` and `services/ai_os/aios_mcp_lib.py`.

Delete the entire `services/ai_os/systemd/` directory. Before deleting, diff three of its units against their `systemd/system/` twins and confirm the latter are authoritative; report the result.

Replace `bin/aios-gpu-mode` with a symlink to `../services/ai_os/aios_gpu_mode.py`.

Delete `services/ai_os/upgrade_os_pipeline.sh`, `_v3`, `_v4`. Rename `_v5` to `upgrade_os_pipeline.sh`.

**Accept:** full suite passes; `git status --porcelain` shows only intended deletions; `python -m aios.mcp.server --help` works.

**Commit:** `chore: phase 5 - delete aios_mcp.py, aios_mcp_lib.py, duplicate units`

---

## 11. Reporting

Before each commit, state plainly: phase number; files created and deleted; every function collapsed or renamed and into what; any capability tag added to `router_config.json`; anything in this letter that did not match the code; and the exact output of the acceptance check. Plain text, no diffs.

## 12. Stop conditions

Stop and ask if:

- the toplevel is not `/mnt/nvme-fast/CACHYOS_MCP_SERVER`, or the branch is not `refactor/aios-package`
- `router_config.json` is missing or unparseable
- a schema disagrees with its handler in a way you cannot resolve without editing the schema
- `config.MEMORY_DB` does not exist and `AIOS_DATA` does not explain it
- a phase's acceptance check fails twice
- anything requires writing under `/etc/` or `~/.config/`
- `origin/CLEAN_UP` turns out to carry unique commits not on `main`

---

## Invocation

```
cd /mnt/nvme-fast/CACHYOS_MCP_SERVER
gemini -p "Read services/ai_os/docs/REFACTOR_LETTER.md. Execute phase 0 only. Report per section 11. Do not commit until I approve."
```

One phase per session.

---

## Notes for the operator

- `pre-refactor` tag is the rollback: `git reset --hard pre-refactor`.
- Do not merge to `main` until `tests/test_transport.py` passes *as `aicockpit`*, since the unit runs as that user.
- `cachyos` deploys on push. `bin/aios-push-live` is the only sanctioned path to it.
