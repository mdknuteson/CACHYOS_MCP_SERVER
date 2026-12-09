"""Stash GraphQL helpers for cloud-stack MCP."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

CONFIG = Path(__file__).resolve().parent.parent / "cloud_stack.json"


def load_stack() -> dict[str, Any]:
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def _read_stash_config_api_key() -> str:
    cfg_path = Path(__file__).resolve().parent.parent / "stash-runtime" / "config" / "config.yml"
    try:
        for line in cfg_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("api_key:"):
                return line.split(":", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


def stash_headers() -> dict[str, str]:
    h = {"Content-Type": "application/json", "Accept": "application/json"}
    key = os.environ.get(load_stack().get("stash_api_key_env", "STASH_API_KEY"), "").strip()
    if not key:
        key = _read_stash_config_api_key()
    if key:
        h["ApiKey"] = key
    return h


def stash_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = load_stack()
    url = cfg.get("stash_graphql", "http://127.0.0.1:9999/graphql")
    payload = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers=stash_headers(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Stash HTTP {exc.code}: {body[:400]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Stash unreachable at {url}: {exc}") from exc


def stash_health() -> dict[str, Any]:
    try:
        data = stash_graphql("query { version { version } }")
        ver = (data.get("data") or {}).get("version", {})
        return {"ok": True, "version": ver.get("version"), "url": load_stack()["stash_graphql"]}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "url": load_stack().get("stash_graphql")}


def stash_stats() -> dict[str, Any]:
    q = """
    query {
      findScenes(filter: { per_page: 1 }) { count }
      findStudios(filter: { per_page: 1 }) { count }
      findPerformers(filter: { per_page: 1 }) { count }
      findTags(filter: { per_page: 1 }) { count }
    }
    """
    data = stash_graphql(q)
    d = data.get("data") or {}
    return {
        "scenes": d.get("findScenes", {}).get("count"),
        "studios": d.get("findStudios", {}).get("count"),
        "performers": d.get("findPerformers", {}).get("count"),
        "tags": d.get("findTags", {}).get("count"),
    }


def stash_find_scenes(
    *,
    query: str = "",
    tags: list[str] | None = None,
    per_page: int = 10,
    page: int = 1,
) -> dict[str, Any]:
    per_page = min(max(per_page, 1), 40)
    page = max(page, 1)
    gql = """
    query Find($filter: FindFilterType, $scene_filter: SceneFilterType) {
      findScenes(filter: $filter, scene_filter: $scene_filter) {
        count
        scenes {
          id
          title
          date
          rating100
          paths { screenshot stream }
          studio { name }
          tags { name }
          performers { name }
        }
      }
    }
    """
    variables: dict[str, Any] = {
        "filter": {"q": query, "per_page": per_page, "page": page},
        "scene_filter": {},
    }
    if tags:
        variables["scene_filter"] = {
            "tags": {"modifier": "INCLUDES", "value": tags[:8]},
        }
    data = stash_graphql(gql, variables)
    block = (data.get("data") or {}).get("findScenes") or {}
    scenes = []
    for s in block.get("scenes") or []:
        scenes.append(
            {
                "id": s.get("id"),
                "title": s.get("title"),
                "studio": (s.get("studio") or {}).get("name"),
                "tags": [t.get("name") for t in (s.get("tags") or [])],
                "performers": [p.get("name") for p in (s.get("performers") or [])],
                "rating100": s.get("rating100"),
            }
        )
    return {"count": block.get("count"), "scenes": scenes, "query": query, "tags": tags or []}


def stash_taste_rank(*, limit: int = 12) -> dict[str, Any]:
    """Default Eros taste tags from project handoff."""
    tags = ["Hairy", "Bear", "Daddy Roleplay", "Leather", "Beard"]
    return stash_find_scenes(tags=tags, per_page=limit)