#!/mnt/nvme-fast/venvs/compute/bin/python
"""
aios_rag.py - Private Local Semantic + Keyword RAG Index for AI_OS (Track A)

Uses:
  - Local Ollama `nomic-embed-text` (127.0.0.1:11434) for 768-d private embeddings ($0, offline)
  - DuckDB 2.x on /mnt/nvme-fast/scratch/rag.duckdb + NumPy vectorized cosine similarity
  - Incremental SHA256 file hashing (only re-embeds modified documents)
  - Strict secret hygiene (never indexes secrets.env, vault.key, tokens, .git, or binaries)
  - Optional grounded Q&A via local aios-router (http://127.0.0.1:8099/v1/chat/completions)

Usage:
  aios_rag.py index
  aios_rag.py search "<query>" [--top 5]
  aios_rag.py ask "<question>" [--route local|auto] [--top 5]
  aios_rag.py stats
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import duckdb
import numpy as np

RAG_DB = Path("/mnt/nvme-fast/scratch/rag.duckdb")
MEMORY_DB = Path("/home/mknuteson/AI_OS/aios_memory.db")
OLLAMA_EMBED_URL = "http://127.0.0.1:11434/api/embed"
ROUTER_CHAT_URL = "http://127.0.0.1:8099/v1/chat/completions"
EMBED_MODEL = "nomic-embed-text"

INDEX_ROOTS = [
    Path("/home/mknuteson/AI_OS"),
    Path("/home/arkan/antigravity-web-console"),
    Path("/home/arkan/Projects"),
]
ALLOWED_EXTS = {".py", ".sh", ".md", ".json", ".toml", ".service", ".timer", ".conf", ".txt", ".nix"}
DENY_NAMES = {"secrets.env", "vault.key", "token", ".aios_bridge_token", "rclone.conf"}
DENY_DIRS = {".git", "__pycache__", "node_modules", ".venv", ".cache"}
MAX_FILE_BYTES = 256 * 1024
CHUNK_CHARS = 1400
CHUNK_OVERLAP = 200


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def init_db() -> duckdb.DuckDBPyConnection:
    RAG_DB.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(RAG_DB))
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS chunks (
            doc_id VARCHAR,
            source VARCHAR,
            chunk_idx INTEGER,
            content_hash VARCHAR,
            text VARCHAR,
            embedding DOUBLE[],
            updated_at VARCHAR
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS doc_hashes (
            doc_id VARCHAR PRIMARY KEY,
            content_hash VARCHAR,
            updated_at VARCHAR
        )
        """
    )
    return con


def embed_texts(texts: list[str]) -> list[list[float]]:
    payload = json.dumps({"model": EMBED_MODEL, "input": texts}).encode("utf-8")
    req = urllib.request.Request(
        OLLAMA_EMBED_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["embeddings"]


def chunk_text(text: str) -> list[str]:
    text = text.strip()
    if not text:
        return []
    if len(text) <= CHUNK_CHARS:
        return [text]
    chunks: list[str] = []
    step = CHUNK_CHARS - CHUNK_OVERLAP
    for i in range(0, len(text), step):
        part = text[i : i + CHUNK_CHARS].strip()
        if part:
            chunks.append(part)
        if i + CHUNK_CHARS >= len(text):
            break
    return chunks


def collect_documents() -> list[tuple[str, str, str]]:
    """Return list of (doc_id, source_label, text)."""
    docs: list[tuple[str, str, str]] = []

    for root in INDEX_ROOTS:
        if not root.is_dir():
            continue
        for p in sorted(root.rglob("*")):
            if any(part in DENY_DIRS for part in p.parts):
                continue
            if not p.is_file() or p.name in DENY_NAMES:
                continue
            if p.suffix.lower() not in ALLOWED_EXTS:
                continue
            try:
                if p.stat().st_size > MAX_FILE_BYTES:
                    continue
                content = p.read_text(encoding="utf-8", errors="ignore")
                if content.strip():
                    docs.append((str(p), f"file:{p}", content))
            except OSError:
                continue

    if MEMORY_DB.is_file():
        mconn = sqlite3.connect(f"file:{MEMORY_DB}?mode=ro", uri=True)
        mconn.row_factory = sqlite3.Row
        try:
            for r in mconn.execute("SELECT id, topic, decision, rationale FROM decisions WHERE status='active'"):
                docs.append(
                    (
                        f"memory:decision:{r['id']}",
                        f"memory/decision/{r['topic']}",
                        f"[Decision: {r['topic']}] {r['decision']}\nRationale: {r['rationale'] or ''}",
                    )
                )
            for r in mconn.execute("SELECT id, domain, title, detail FROM lessons"):
                docs.append(
                    (
                        f"memory:lesson:{r['id']}",
                        f"memory/lesson/{r['domain']}",
                        f"[Lesson: {r['domain']} - {r['title']}]\n{r['detail']}",
                    )
                )
            for r in mconn.execute("SELECT name, purpose, command FROM runbooks"):
                docs.append(
                    (
                        f"memory:runbook:{r['name']}",
                        f"memory/runbook/{r['name']}",
                        f"[Runbook: {r['name']}] {r['purpose']}\nCommand: {r['command']}",
                    )
                )
            for r in mconn.execute("SELECT id, timestamp, area, summary, verification FROM change_log ORDER BY id DESC LIMIT 40"):
                docs.append(
                    (
                        f"memory:change:{r['id']}",
                        f"memory/change/{r['area']}",
                        f"[Change {r['timestamp']} ({r['area']})] {r['summary']}\nVerification: {r['verification'] or ''}",
                    )
                )
        finally:
            mconn.close()

    return docs


def cmd_index() -> int:
    t0 = time.monotonic()
    con = init_db()
    existing = dict(con.execute("SELECT doc_id, content_hash FROM doc_hashes").fetchall())
    docs = collect_documents()
    seen_ids: set[str] = set()
    embedded_docs = 0
    embedded_chunks = 0
    skipped_docs = 0

    for doc_id, source, text in docs:
        seen_ids.add(doc_id)
        h = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if existing.get(doc_id) == h:
            skipped_docs += 1
            continue
        chunks = chunk_text(text)
        if not chunks:
            continue
        # Batch embed up to 16 chunks at a time
        vecs: list[list[float]] = []
        for i in range(0, len(chunks), 16):
            vecs.extend(embed_texts(chunks[i : i + 16]))

        now = utc_now()
        con.execute("DELETE FROM chunks WHERE doc_id = ?", [doc_id])
        for idx, (ctext, vec) in enumerate(zip(chunks, vecs)):
            con.execute(
                "INSERT INTO chunks VALUES (?, ?, ?, ?, ?, ?, ?)",
                [doc_id, source, idx, h, ctext, vec, now],
            )
        con.execute(
            "INSERT OR REPLACE INTO doc_hashes VALUES (?, ?, ?)",
            [doc_id, h, now],
        )
        embedded_docs += 1
        embedded_chunks += len(chunks)

    # Prune deleted docs
    stale = set(existing) - seen_ids
    for sid in stale:
        con.execute("DELETE FROM chunks WHERE doc_id = ?", [sid])
        con.execute("DELETE FROM doc_hashes WHERE doc_id = ?", [sid])

    total_chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    total_docs = con.execute("SELECT COUNT(*) FROM doc_hashes").fetchone()[0]
    con.close()

    print(
        json.dumps(
            {
                "ok": True,
                "duration_sec": round(time.monotonic() - t0, 2),
                "embedded_docs": embedded_docs,
                "embedded_chunks": embedded_chunks,
                "skipped_unchanged": skipped_docs,
                "pruned_stale": len(stale),
                "total_docs": total_docs,
                "total_chunks": total_chunks,
                "db": str(RAG_DB),
            },
            indent=2,
        )
    )
    return 0


def retrieve(query: str, top: int = 5) -> list[dict[str, Any]]:
    con = init_db()
    rows = con.execute("SELECT source, chunk_idx, text, embedding FROM chunks").fetchall()
    con.close()
    if not rows:
        return []

    q_vec = np.array(embed_texts([query])[0], dtype=np.float32)
    q_norm = np.linalg.norm(q_vec) + 1e-9
    mat = np.array([r[3] for r in rows], dtype=np.float32)
    norms = np.linalg.norm(mat, axis=1) + 1e-9
    cos = (mat @ q_vec) / (norms * q_norm)

    # Lightweight keyword boost for exact identifier matches
    terms = [w.lower() for w in query.split() if len(w) >= 3]
    scores = cos.copy()
    if terms:
        for i, r in enumerate(rows):
            low = r[2].lower()
            hits = sum(1 for t in terms if t in low)
            scores[i] += 0.04 * min(hits, 4)

    top_idx = np.argsort(-scores)[:top]
    results: list[dict[str, Any]] = []
    for idx in top_idx:
        r = rows[int(idx)]
        results.append(
            {
                "score": round(float(scores[int(idx)]), 4),
                "cosine": round(float(cos[int(idx)]), 4),
                "source": r[0],
                "chunk_idx": r[1],
                "snippet": r[2][:500],
            }
        )
    return results


def stats_dict() -> dict[str, Any]:
    con = init_db()
    total_docs = con.execute("SELECT COUNT(*) FROM doc_hashes").fetchone()[0]
    total_chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    con.close()
    size_mb = round(RAG_DB.stat().st_size / (1024 * 1024), 2) if RAG_DB.is_file() else 0.0
    return {
        "db": str(RAG_DB),
        "embed_model": EMBED_MODEL,
        "total_docs": total_docs,
        "total_chunks": total_chunks,
        "db_size_mb": size_mb,
    }


def ask_dict(question: str, route: str, top: int) -> dict[str, Any]:
    hits = retrieve(question, top)
    context = "\n\n---\n\n".join(f"[{h['source']}#{h['chunk_idx']}]\n{h['snippet']}" for h in hits)
    payload = json.dumps(
        {
            "model": route,
            "messages": [
                {
                    "role": "system",
                    "content": "Answer concisely using ONLY the provided AI_OS local knowledge context. Cite source paths.",
                },
                {"role": "user", "content": f"Context:\n{context}\n\nQuestion: {question}"},
            ],
            "max_tokens": 512,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        ROUTER_CHAT_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    ans = data["choices"][0]["message"]["content"]
    return {"question": question, "route": route, "answer": ans, "sources": [h["source"] for h in hits], "hits": hits}


def cmd_search(query: str, top: int) -> int:
    hits = retrieve(query, top)
    print(json.dumps(hits, indent=2))
    return 0


def cmd_ask(question: str, route: str, top: int) -> int:
    out = ask_dict(question, route, top)
    print(out["answer"])
    print("\nSources:", out["sources"])
    return 0


def cmd_stats() -> int:
    print(json.dumps(stats_dict(), indent=2))
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS Private Local RAG Index (DuckDB + Ollama nomic-embed-text)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("index")
    sub.add_parser("stats")
    ps = sub.add_parser("search")
    ps.add_argument("query")
    ps.add_argument("--top", type=int, default=5)
    pa = sub.add_parser("ask")
    pa.add_argument("question")
    pa.add_argument("--route", default="local")
    pa.add_argument("--top", type=int, default=5)

    args = p.parse_args()
    if args.cmd == "index":
        return cmd_index()
    if args.cmd == "stats":
        return cmd_stats()
    if args.cmd == "search":
        return cmd_search(args.query, args.top)
    if args.cmd == "ask":
        return cmd_ask(args.question, args.route, args.top)
    return 2


if __name__ == "__main__":
    sys.exit(main())
