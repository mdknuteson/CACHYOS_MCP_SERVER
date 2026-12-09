#!/usr/bin/env python3
"""
poormans_github_server.py — Zero-dependency live "Poor Man's GitHub" web UI for any git repo.

Serves a real-time GitHub-style web interface directly from the git repository:
  - /                       -> Directory tree + README.md
  - /tree/<path>            -> Browse any subdirectory
  - /blob/<path>            -> Line-numbered file viewer + raw download link
  - /raw/<path>             -> Raw file content (text/plain or proper MIME)
  - /commits                -> Git commit history
  - /commit/<sha>           -> Commit metadata + colorized unified diff
  - /search?q=<term>        -> Fast git-grep / filename search
  - /api/tree               -> JSON repo tree & metadata

Works on Windows or Linux (CachyOS). Run locally or host on cachyos via Tailscale!
"""
from __future__ import annotations

import argparse
import html
import json
import mimetypes
import subprocess
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=repo,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return res.stdout if res.returncode == 0 else ""


CSS = """
:root { --bg:#0d1117; --panel:#161b22; --border:#30363d; --text:#e6edf3; --muted:#8b949e; --accent:#f0a500; --link:#58a6ff; --add:#193524; --del:#3c1618; }
* { box-sizing:border-box; }
body { margin:0; font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif; background:var(--bg); color:var(--text); }
header { background:var(--panel); border-bottom:1px solid var(--border); padding:12px 24px; display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:12px; }
nav a { color:var(--text); text-decoration:none; margin-right:16px; font-weight:600; }
nav a:hover { color:var(--accent); }
.badge { font-size:12px; padding:2px 8px; border-radius:999px; border:1px solid var(--border); color:var(--accent); background:#1f1a0d; font-family:ui-monospace,Consolas,monospace; }
main { max-width:1200px; margin:20px auto; padding:0 20px 60px; }
.card { background:var(--panel); border:1px solid var(--border); border-radius:8px; overflow:hidden; margin-bottom:18px; }
.card-hd { padding:10px 14px; border-bottom:1px solid var(--border); font-weight:600; display:flex; justify-content:space-between; align-items:center; background:#1c2128; }
table { width:100%; border-collapse:collapse; }
tr { border-bottom:1px solid #21262d; }
tr:hover { background:#1f242c; }
td { padding:7px 14px; }
a { color:var(--link); text-decoration:none; }
a:hover { text-decoration:underline; }
.mono { font-family:ui-monospace,SFMono-Regular,Consolas,monospace; font-size:12.5px; }
.muted { color:var(--muted); font-size:12px; }
pre.code { margin:0; padding:12px 16px; overflow:auto; background:#0b0f14; font:12.5px/1.55 ui-monospace,Consolas,monospace; }
.ln { display:inline-block; width:46px; color:#6e7681; user-select:none; text-align:right; padding-right:12px; }
.diff-add { background:var(--add); display:block; }
.diff-del { background:var(--del); display:block; }
.diff-hdr { color:var(--accent); display:block; font-weight:600; }
form.search input { padding:6px 10px; border-radius:6px; border:1px solid var(--border); background:var(--bg); color:var(--text); width:240px; }
"""


def layout(repo: Path, title: str, body: str) -> bytes:
    branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip() or "main"
    head = git(repo, "rev-parse", "--short", "HEAD").strip() or "working"
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)} — {html.escape(repo.name)}</title><style>{CSS}</style></head>
<body>
<header>
  <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
    <strong style="font-size:16px"><a href="/" style="color:var(--text)">{html.escape(repo.name)}</a></strong>
    <span class="badge">{html.escape(branch)}</span>
    <span class="badge">{html.escape(head)}</span>
    <nav style="margin-left:12px">
      <a href="/">Code</a>
      <a href="/commits">Commits</a>
      <a href="/api/tree">JSON API</a>
    </nav>
  </div>
  <form class="search" action="/search" method="get">
    <input type="search" name="q" placeholder="Search files or code...">
  </form>
</header>
<main>{body}</main>
</body></html>"""
    return page.encode("utf-8")


def make_handler(repo: Path):
    repo = repo.resolve()

    class Handler(BaseHTTPRequestHandler):
        def send_html(self, status: int, title: str, body: str) -> None:
            data = layout(repo, title, body)
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def send_json(self, obj: object) -> None:
            data = json.dumps(obj, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def safe_path(self, rel: str) -> Path | None:
            rel = urllib.parse.unquote(rel).strip("/")
            p = (repo / rel).resolve()
            try:
                p.relative_to(repo)
            except ValueError:
                return None
            if ".git" in p.relative_to(repo).parts or p.name == "mandate.md":
                return None
            return p

        def render_tree(self, rel: str) -> None:
            target = self.safe_path(rel) if rel else repo
            if not target or not target.is_dir():
                self.send_html(404, "Not Found", "<p>Directory not found.</p>")
                return

            tracked = set(git(repo, "ls-files").splitlines())
            prefix = (rel.strip("/") + "/") if rel.strip("/") else ""
            subdirs: dict[str, int] = {}
            files: list[tuple[str, int]] = []

            for f in sorted(tracked):
                if not f.startswith(prefix):
                    continue
                rest = f[len(prefix) :]
                if "/" in rest:
                    d = rest.split("/", 1)[0]
                    subdirs[d] = subdirs.get(d, 0) + 1
                else:
                    fp = repo / f
                    files.append((rest, fp.stat().st_size if fp.is_file() else 0))

            # Breadcrumbs
            crumbs = [f'<a href="/">{html.escape(repo.name)}</a>']
            if rel.strip("/"):
                acc = ""
                for seg in rel.strip("/").split("/"):
                    acc = f"{acc}/{seg}" if acc else seg
                    crumbs.append(f'<a href="/tree/{urllib.parse.quote(acc)}">{html.escape(seg)}</a>')
            crumb_html = " / ".join(crumbs)

            rows = []
            if rel.strip("/"):
                parent = "/".join(rel.strip("/").split("/")[:-1])
                href = f"/tree/{urllib.parse.quote(parent)}" if parent else "/"
                rows.append(f'<tr><td class="mono"><a href="{href}">..</a></td><td class="muted" style="text-align:right">parent</td></tr>')
            for d in sorted(subdirs):
                nxt = f"{prefix}{d}"
                rows.append(
                    f'<tr><td class="mono"><a href="/tree/{urllib.parse.quote(nxt)}">📁 {html.escape(d)}/</a></td>'
                    f'<td class="muted mono" style="text-align:right">{subdirs[d]} files</td></tr>'
                )
            for fn, sz in files:
                nxt = f"{prefix}{fn}"
                rows.append(
                    f'<tr><td class="mono"><a href="/blob/{urllib.parse.quote(nxt)}">📄 {html.escape(fn)}</a></td>'
                    f'<td class="muted mono" style="text-align:right">{sz:,} B</td></tr>'
                )

            body = f"""
            <div class="card">
              <div class="card-hd"><div>{crumb_html}</div><span class="muted">{len(subdirs)} dirs · {len(files)} files</span></div>
              <table>{''.join(rows)}</table>
            </div>"""

            readme = target / "README.md"
            if readme.is_file():
                txt = readme.read_text(encoding="utf-8", errors="replace")
                body += f"""
                <div class="card">
                  <div class="card-hd"><span>README.md</span><a class="muted" href="/raw/{urllib.parse.quote(prefix + 'README.md')}">Raw</a></div>
                  <pre class="code">{html.escape(txt)}</pre>
                </div>"""
            self.send_html(200, rel or repo.name, body)

        def render_blob(self, rel: str) -> None:
            p = self.safe_path(rel)
            if not p or not p.is_file():
                self.send_html(404, "Not Found", "<p>File not found.</p>")
                return
            size = p.stat().st_size
            raw_url = f"/raw/{urllib.parse.quote(rel.strip('/'))}"
            parent = "/".join(rel.strip("/").split("/")[:-1])
            back = f"/tree/{urllib.parse.quote(parent)}" if parent else "/"
            if size > 1_500_000:
                body = f'<div class="card"><div class="card-hd"><span>{html.escape(rel)}</span><a href="{raw_url}">Download Raw ({size:,} B)</a></div><div style="padding:16px">File too large to inline.</div></div>'
                self.send_html(200, rel, body)
                return
            text = p.read_text(encoding="utf-8", errors="replace")
            numbered = "\n".join(
                f'<span class="ln">{i}</span>{html.escape(line)}'
                for i, line in enumerate(text.splitlines(), 1)
            )
            body = f"""
            <div class="card">
              <div class="card-hd">
                <span class="mono"><a href="{back}">←</a> {html.escape(rel)}</span>
                <span><span class="muted">{size:,} B</span> · <a href="{raw_url}">Raw</a></span>
              </div>
              <pre class="code">{numbered}</pre>
            </div>"""
            self.send_html(200, rel, body)

        def render_raw(self, rel: str) -> None:
            p = self.safe_path(rel)
            if not p or not p.is_file():
                self.send_error(404)
                return
            data = p.read_bytes()
            ctype, _ = mimetypes.guess_type(str(p))
            if not ctype or ctype.startswith("text/") or p.suffix in (".py", ".sh", ".service", ".timer", ".json", ".md", ".yaml", ".yml", ".toml"):
                ctype = "text/plain; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def render_commits(self) -> None:
            raw = git(repo, "log", "--pretty=format:%h|%ad|%an|%s", "--date=short", "-n", "50")
            rows = []
            for line in raw.splitlines():
                parts = line.split("|", 3)
                if len(parts) == 4:
                    sha, dt, author, msg = parts
                    rows.append(
                        f'<tr><td class="mono" style="width:90px"><a href="/commit/{sha}">{sha}</a></td>'
                        f'<td><a href="/commit/{sha}">{html.escape(msg)}</a></td>'
                        f'<td class="muted" style="text-align:right;white-space:nowrap">{html.escape(author)} · {dt}</td></tr>'
                    )
            body = f'<div class="card"><div class="card-hd">Commit History</div><table>{"".join(rows)}</table></div>'
            self.send_html(200, "Commits", body)

        def render_commit(self, sha: str) -> None:
            if not all(c in "0123456789abcdefABCDEF" for c in sha) or len(sha) < 4:
                self.send_html(400, "Bad SHA", "<p>Invalid commit SHA.</p>")
                return
            out = git(repo, "show", "--stat", "--patch", sha)
            if not out:
                self.send_html(404, "Not Found", "<p>Commit not found.</p>")
                return
            lines = []
            for line in out.splitlines()[:2500]:
                esc = html.escape(line)
                if line.startswith("+") and not line.startswith("+++"):
                    lines.append(f'<span class="diff-add">{esc}</span>')
                elif line.startswith("-") and not line.startswith("---"):
                    lines.append(f'<span class="diff-del">{esc}</span>')
                elif line.startswith("diff --git") or line.startswith("@@"):
                    lines.append(f'<span class="diff-hdr">{esc}</span>')
                else:
                    lines.append(esc)
            body = f'<div class="card"><div class="card-hd">Commit {html.escape(sha)}</div><pre class="code">{"".join(l + chr(10) for l in lines)}</pre></div>'
            self.send_html(200, f"Commit {sha}", body)

        def render_search(self, query: str) -> None:
            q = query.strip()
            if not q:
                self.render_tree("")
                return
            tracked = git(repo, "ls-files").splitlines()
            path_hits = [f for f in tracked if q.lower() in f.lower()][:100]
            grep_out = git(repo, "grep", "-n", "-i", "--max-count=3", q)[:20000]
            rows = [f'<tr><td class="mono"><a href="/blob/{urllib.parse.quote(f)}">{html.escape(f)}</a></td></tr>' for f in path_hits]
            body = f"""
            <div class="card"><div class="card-hd">Path Matches for "{html.escape(q)}" ({len(path_hits)})</div><table>{''.join(rows) or '<tr><td class="muted">No path matches</td></tr>'}</table></div>
            <div class="card"><div class="card-hd">Content Matches (git grep)</div><pre class="code">{html.escape(grep_out or 'No content matches')}</pre></div>"""
            self.send_html(200, f"Search: {q}", body)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            if path == "/" or path == "/tree" or path == "/tree/":
                self.render_tree("")
            elif path.startswith("/tree/"):
                self.render_tree(path[6:])
            elif path.startswith("/blob/"):
                self.render_blob(path[6:])
            elif path.startswith("/raw/"):
                self.render_raw(path[5:])
            elif path == "/commits":
                self.render_commits()
            elif path.startswith("/commit/"):
                self.render_commit(path[8:].strip("/"))
            elif path == "/search":
                qs = urllib.parse.parse_qs(parsed.query)
                self.render_search(qs.get("q", [""])[0])
            elif path == "/api/tree":
                files = git(repo, "ls-files").splitlines()
                self.send_json({
                    "repo": repo.name,
                    "branch": git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                    "head": git(repo, "rev-parse", "HEAD").strip(),
                    "file_count": len(files),
                    "files": files,
                })
            else:
                self.send_html(404, "Not Found", "<p>Route not found.</p>")

        def log_message(self, fmt: str, *args) -> None:
            pass

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser(description="Serve a live Poor Man's GitHub web UI for a git repository.")
    ap.add_argument("--repo", default=str(Path(__file__).resolve().parent.parent), help="Path to git repo")
    ap.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    ap.add_argument("--port", type=int, default=8118, help="Bind port (default: 8118)")
    args = ap.parse_args()

    repo = Path(args.repo).resolve()
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(repo))
    print(f"[poormans-github] Serving {repo} on http://{args.host}:{args.port}", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
