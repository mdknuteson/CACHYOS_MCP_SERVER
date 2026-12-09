#!/usr/bin/env python3
"""
build_poormans_github.py — Generate static Poor Man's GitHub artifacts at the repo root:
  1. REPO_TREE.md  — Markdown index of the git repository structure, branches, commits, and files.
  2. index.html    — Standalone zero-dependency GitHub-style repo explorer (works offline via file:// or HTTP).

Run after committing changes to keep the browsable snapshot in sync with git HEAD.
"""
from __future__ import annotations

import html
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def git(*args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return res.stdout.strip() if res.returncode == 0 else ""


def collect_repo_data() -> dict:
    branch = git("rev-parse", "--abbrev-ref", "HEAD") or "main"
    head_sha = git("rev-parse", "--short", "HEAD") or "uncommitted"
    commits_raw = git("log", "--pretty=format:%h|%ad|%an|%s", "--date=short", "-n", "30")
    commits = []
    for line in commits_raw.splitlines():
        parts = line.split("|", 3)
        if len(parts) == 4:
            commits.append({"sha": parts[0], "date": parts[1], "author": parts[2], "subject": parts[3]})

    tracked_raw = git("ls-files")
    if tracked_raw:
        rel_files = sorted(tracked_raw.splitlines())
    else:
        rel_files = sorted(
            p.relative_to(REPO_ROOT).as_posix()
            for p in REPO_ROOT.rglob("*")
            if p.is_file() and ".git" not in p.parts and p.name != "mandate.md"
        )

    files = []
    total_bytes = 0
    for rel in rel_files:
        p = REPO_ROOT / rel
        if not p.is_file():
            continue
        size = p.stat().st_size
        total_bytes += size
        files.append({"path": rel, "size": size})

    mcp_inv = {}
    mcp_path = REPO_ROOT / "manifests" / "mcp-tools-inventory.json"
    if mcp_path.is_file():
        try:
            mcp_inv = json.loads(mcp_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    host_manifest = {}
    hm_path = REPO_ROOT / "manifests" / "host-manifest.json"
    if hm_path.is_file():
        try:
            host_manifest = json.loads(hm_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    readme = ""
    rm_path = REPO_ROOT / "README.md"
    if rm_path.is_file():
        readme = rm_path.read_text(encoding="utf-8", errors="replace")

    return {
        "repo_name": REPO_ROOT.name,
        "branch": branch,
        "head": head_sha,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "file_count": len(files),
        "total_bytes": total_bytes,
        "commits": commits,
        "files": files,
        "mcp_inventory": mcp_inv,
        "host": host_manifest,
        "readme": readme,
    }


def write_repo_tree_md(data: dict) -> None:
    lines = [
        f"# {data['repo_name']} — Repository Map (Poor Man's GitHub)",
        "",
        f"- **Branch:** `{data['branch']}` (`{data['head']}`)",
        f"- **Tracked Files:** {data['file_count']} ({data['total_bytes'] / 1024 / 1024:.2f} MB)",
        f"- **Updated:** {data['generated_at_utc']}",
        f"- **Live Host:** `cachyos` (LAN `192.168.8.222` / Tailscale `100.72.56.35` / `cachyos.tail2c7e84.ts.net`)",
        f"- **Primary MCP Endpoint:** `http://cachyos:8109/mcp`",
        "",
        "## Recent Commits",
        "",
        "| Commit | Date | Author | Message |",
        "|---|---|---|---|",
    ]
    for c in data["commits"][:15]:
        lines.append(f"| `{c['sha']}` | {c['date']} | {c['author']} | {c['subject']} |")

    lines += ["", "## Top-Level Directories", "", "| Directory | Files | Size |", "|---|---|---|"]
    buckets: dict[str, list[dict]] = {}
    for f in data["files"]:
        top = f["path"].split("/", 1)[0] if "/" in f["path"] else "(root)"
        buckets.setdefault(top, []).append(f)
    for top in sorted(buckets):
        items = buckets[top]
        sz = sum(x["size"] for x in items)
        lines.append(f"| `{top}` | {len(items)} | {sz / 1024:.1f} KB |")

    lines += ["", "## Full File Index", ""]
    for top in sorted(buckets):
        lines.append(f"### `{top}`")
        lines.append("")
        for f in buckets[top]:
            lines.append(f"- [`{f['path']}`](./{f['path']}) ({f['size']:,} B)")
        lines.append("")

    (REPO_ROOT / "REPO_TREE.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")


def write_static_html(data: dict) -> None:
    payload_json = json.dumps(data).replace("</", "<\\/")
    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(data['repo_name'])} — Poor Man's GitHub</title>
<style>
  :root {{ --bg:#0d1117; --panel:#161b22; --border:#30363d; --text:#e6edf3; --muted:#8b949e; --accent:#f0a500; --link:#58a6ff; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif; background:var(--bg); color:var(--text); }}
  header {{ background:var(--panel); border-bottom:1px solid var(--border); padding:14px 24px; display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:12px; }}
  .brand {{ font-size:18px; font-weight:700; display:flex; align-items:center; gap:10px; }}
  .badge {{ font-size:12px; padding:2px 8px; border-radius:999px; border:1px solid var(--border); color:var(--accent); background:#1f1a0d; font-family:ui-monospace,Consolas,monospace; }}
  main {{ max-width:1280px; margin:20px auto; padding:0 20px 60px; display:grid; grid-template-columns:280px 1fr; gap:20px; }}
  @media (max-width:900px) {{ main {{ grid-template-columns:1fr; }} }}
  .card {{ background:var(--panel); border:1px solid var(--border); border-radius:8px; overflow:hidden; margin-bottom:16px; }}
  .card-hd {{ padding:10px 14px; border-bottom:1px solid var(--border); font-weight:600; display:flex; justify-content:space-between; align-items:center; gap:8px; background:#1c2128; }}
  .card-bd {{ padding:12px 14px; }}
  input[type=search] {{ width:100%; padding:8px 10px; border-radius:6px; border:1px solid var(--border); background:var(--bg); color:var(--text); }}
  .tree-list {{ list-style:none; margin:0; padding:0; max-height:70vh; overflow:auto; }}
  .tree-list li {{ border-bottom:1px solid #21262d; padding:6px 12px; display:flex; justify-content:space-between; align-items:center; gap:8px; }}
  .tree-list li:hover {{ background:#1f242c; }}
  a {{ color:var(--link); text-decoration:none; }}
  a:hover {{ text-decoration:underline; }}
  .mono {{ font-family:ui-monospace,SFMono-Regular,Consolas,monospace; font-size:12.5px; }}
  .muted {{ color:var(--muted); font-size:12px; }}
  .tabs {{ display:flex; gap:8px; margin-bottom:14px; flex-wrap:wrap; }}
  .tab {{ padding:6px 12px; border:1px solid var(--border); border-radius:6px; background:var(--panel); color:var(--text); cursor:pointer; }}
  .tab.active {{ border-color:var(--accent); color:var(--accent); }}
  pre {{ margin:0; padding:14px; overflow:auto; background:#0b0f14; border-radius:6px; border:1px solid #21262d; font:12.5px/1.5 ui-monospace,Consolas,monospace; white-space:pre-wrap; word-break:break-word; }}
  .crumbs {{ display:flex; gap:6px; align-items:center; flex-wrap:wrap; font-size:13px; }}
  .pill {{ display:inline-block; padding:2px 7px; border-radius:6px; background:#21262d; color:var(--muted); font-size:11.5px; }}
</style>
</head>
<body>
<header>
  <div class="brand">
    <span>CACHYOS_MCP_SERVER</span>
    <span class="badge" id="branchBadge"></span>
    <span class="badge" id="headBadge"></span>
  </div>
  <div class="muted" id="metaLine"></div>
</header>
<main>
  <aside>
    <div class="card">
      <div class="card-hd">Filter Files</div>
      <div class="card-bd">
        <input id="q" type="search" placeholder="Search path (e.g. aios_mcp, systemd)...">
      </div>
    </div>
    <div class="card">
      <div class="card-hd">Directories</div>
      <ul class="tree-list" id="dirNav"></ul>
    </div>
    <div class="card">
      <div class="card-hd">Live Host Endpoints</div>
      <div class="card-bd mono" style="font-size:12px; line-height:1.8">
        <div>MCP (37): <a href="http://cachyos:8109/mcp">cachyos:8109/mcp</a></div>
        <div>Cockpit: <a href="https://cachyos.tail2c7e84.ts.net:10000">ts.net:10000</a></div>
        <div>Web Console: <a href="https://cachyos.tail2c7e84.ts.net">cachyos.ts.net</a></div>
        <div>Browser noVNC: <a href="https://cachyos.tail2c7e84.ts.net:8443">ts.net:8443</a></div>
      </div>
    </div>
  </aside>
  <section>
    <div class="tabs">
      <button class="tab active" data-tab="files">Code &amp; Tree</button>
      <button class="tab" data-tab="commits">Commits</button>
      <button class="tab" data-tab="mcp">MCP Tools</button>
      <button class="tab" data-tab="readme">README.md</button>
    </div>

    <div id="view-files">
      <div class="card">
        <div class="card-hd">
          <div class="crumbs" id="crumbs"></div>
          <span class="muted" id="countBadge"></span>
        </div>
        <ul class="tree-list" id="fileList"></ul>
      </div>
    </div>

    <div id="view-commits" style="display:none">
      <div class="card">
        <div class="card-hd">Commit History</div>
        <ul class="tree-list" id="commitList"></ul>
      </div>
    </div>

    <div id="view-mcp" style="display:none">
      <div class="card">
        <div class="card-hd">Live MCP Tools Inventory</div>
        <div class="card-bd" id="mcpList"></div>
      </div>
    </div>

    <div id="view-readme" style="display:none">
      <div class="card">
        <div class="card-hd">README.md</div>
        <div class="card-bd"><pre id="readmePre"></pre></div>
      </div>
    </div>
  </section>
</main>
<script>
const DATA = {payload_json};
document.getElementById('branchBadge').textContent = DATA.branch;
document.getElementById('headBadge').textContent = DATA.head;
document.getElementById('metaLine').textContent = `${{DATA.file_count}} tracked files · ${{(DATA.total_bytes/1048576).toFixed(2)}} MB · synced ${{DATA.generated_at_utc}}`;
document.getElementById('readmePre').textContent = DATA.readme;

let curDir = "";
let filterQ = "";

function fmtSize(b) {{
  if (b < 1024) return b + " B";
  if (b < 1048576) return (b/1024).toFixed(1) + " KB";
  return (b/1048576).toFixed(2) + " MB";
}}

function renderDirNav() {{
  const counts = {{}};
  for (const f of DATA.files) {{
    const top = f.path.includes("/") ? f.path.split("/")[0] : "";
    if (top) counts[top] = (counts[top] || 0) + 1;
  }}
  const ul = document.getElementById('dirNav');
  ul.innerHTML = '';
  const allLi = document.createElement('li');
  allLi.innerHTML = `<a href="#" class="mono">/ (root)</a><span class="pill">${{DATA.file_count}}</span>`;
  allLi.querySelector('a').onclick = e => {{ e.preventDefault(); curDir = ""; renderFiles(); }};
  ul.appendChild(allLi);
  Object.keys(counts).sort().forEach(d => {{
    const li = document.createElement('li');
    li.innerHTML = `<a href="#" class="mono">${{d}}/</a><span class="pill">${{counts[d]}}</span>`;
    li.querySelector('a').onclick = e => {{ e.preventDefault(); curDir = d; renderFiles(); }};
    ul.appendChild(li);
  }});
}}

function renderFiles() {{
  const ul = document.getElementById('fileList');
  ul.innerHTML = '';
  const q = filterQ.trim().toLowerCase();

  const crumbs = document.getElementById('crumbs');
  crumbs.innerHTML = '';
  const rootA = document.createElement('a');
  rootA.href = '#'; rootA.textContent = DATA.repo_name;
  rootA.onclick = e => {{ e.preventDefault(); curDir = ""; renderFiles(); }};
  crumbs.appendChild(rootA);
  if (curDir) {{
    let acc = "";
    curDir.split("/").forEach(seg => {{
      acc = acc ? acc + "/" + seg : seg;
      const sep = document.createElement('span'); sep.textContent = "/"; sep.className = "muted";
      crumbs.appendChild(sep);
      const a = document.createElement('a'); a.href = '#'; a.textContent = seg;
      const target = acc;
      a.onclick = e => {{ e.preventDefault(); curDir = target; renderFiles(); }};
      crumbs.appendChild(a);
    }});
  }}

  if (q) {{
    const matched = DATA.files.filter(f => f.path.toLowerCase().includes(q));
    document.getElementById('countBadge').textContent = `${{matched.length}} matches`;
    matched.forEach(f => {{
      const li = document.createElement('li');
      li.innerHTML = `<a class="mono" href="./${{f.path}}" target="_blank">${{f.path}}</a><span class="muted mono">${{fmtSize(f.size)}}</span>`;
      ul.appendChild(li);
    }});
    return;
  }}

  const prefix = curDir ? curDir + "/" : "";
  const subdirs = new Map();
  const directFiles = [];
  for (const f of DATA.files) {{
    if (!f.path.startsWith(prefix)) continue;
    const rest = f.path.slice(prefix.length);
    if (rest.includes("/")) {{
      const sub = rest.split("/")[0];
      subdirs.set(sub, (subdirs.get(sub) || 0) + 1);
    }} else {{
      directFiles.push(f);
    }}
  }}
  document.getElementById('countBadge').textContent = `${{subdirs.size}} dirs · ${{directFiles.length}} files`;

  if (curDir) {{
    const up = curDir.includes("/") ? curDir.slice(0, curDir.lastIndexOf("/")) : "";
    const li = document.createElement('li');
    li.innerHTML = `<a href="#" class="mono">..</a><span class="muted">parent</span>`;
    li.querySelector('a').onclick = e => {{ e.preventDefault(); curDir = up; renderFiles(); }};
    ul.appendChild(li);
  }}

  [...subdirs.keys()].sort().forEach(sub => {{
    const li = document.createElement('li');
    const nextDir = prefix + sub;
    li.innerHTML = `<a href="#" class="mono">📁 ${{sub}}/</a><span class="pill">${{subdirs.get(sub)}} files</span>`;
    li.querySelector('a').onclick = e => {{ e.preventDefault(); curDir = nextDir; renderFiles(); }};
    ul.appendChild(li);
  }});

  directFiles.forEach(f => {{
    const name = f.path.slice(prefix.length);
    const li = document.createElement('li');
    li.innerHTML = `<a class="mono" href="./${{f.path}}" target="_blank">📄 ${{name}}</a><span class="muted mono">${{fmtSize(f.size)}}</span>`;
    ul.appendChild(li);
  }});
}}

function renderCommits() {{
  const ul = document.getElementById('commitList');
  ul.innerHTML = '';
  DATA.commits.forEach(c => {{
    const li = document.createElement('li');
    li.innerHTML = `<div><span class="badge">${{c.sha}}</span> <strong style="margin-left:8px">${{c.subject}}</strong></div><span class="muted">${{c.author}} · ${{c.date}}</span>`;
    ul.appendChild(li);
  }});
}}

function renderMcp() {{
  const box = document.getElementById('mcpList');
  box.innerHTML = '';
  Object.entries(DATA.mcp_inventory || {{}}).forEach(([key, srv]) => {{
    const tools = srv.tools || [];
    const h = document.createElement('h3');
    h.style.margin = '12px 0 6px';
    h.textContent = `${{key}} — ${{tools.length}} tools`;
    box.appendChild(h);
    const ul = document.createElement('ul');
    ul.className = 'tree-list';
    tools.forEach(t => {{
      const li = document.createElement('li');
      const desc = (t.description || '').split('\\n')[0];
      li.innerHTML = `<span class="mono" style="color:var(--accent)">${{t.name}}</span><span class="muted" style="flex:1; text-align:right">${{desc}}</span>`;
      ul.appendChild(li);
    }});
    box.appendChild(ul);
  }});
}}

document.getElementById('q').addEventListener('input', e => {{ filterQ = e.target.value; renderFiles(); }});
document.querySelectorAll('.tab').forEach(btn => {{
  btn.onclick = () => {{
    document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    ['files','commits','mcp','readme'].forEach(t => {{
      document.getElementById('view-' + t).style.display = (btn.dataset.tab === t) ? '' : 'none';
    }});
  }};
}});

renderDirNav();
renderFiles();
renderCommits();
renderMcp();
</script>
</body>
</html>
"""
    (REPO_ROOT / "index.html").write_text(page, encoding="utf-8", newline="\n")


def main() -> int:
    data = collect_repo_data()
    write_repo_tree_md(data)
    write_static_html(data)
    print(f"[OK] Built REPO_TREE.md and index.html ({data['file_count']} files, branch={data['branch']}@{data['head']}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
