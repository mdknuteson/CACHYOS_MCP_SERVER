#!/usr/bin/env python3
"""
osq.py - Fast unified query & mental-state CLI for AI_OS.
Reads /home/mknuteson/AI_OS/os_knowledge.db (telemetry) and
/home/mknuteson/AI_OS/aios_memory.db (persistent AI mental state).

Usage:
  osq boot [--json] [--no-telemetry]         Legacy cold-start briefing or session boot JSON packet
  osq mind boot [--oneline] [--json]         Phase C ritual (persona + telemetry one-liner / brief / JSON)
  osq overview                               Telemetry summary from os_knowledge.db
  osq search <fts5_query> [--limit N] [--type TYPE]
  osq recall <fts5_query> [--limit N]        Search persistent mental state (aios_memory.db)
  osq remember <kind> ...                    Persist a preference/decision/lesson/change/goal/runbook
  osq pkg <pattern>
  osq owns <path_or_basename>
  osq gaps
  osq sql "<SELECT ...>" [--db knowledge|memory]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import aios_memory  # noqa: E402

DB_PATH = Path("/home/mknuteson/AI_OS/os_knowledge.db")
MEM_PATH = aios_memory.MEMORY_DB_PATH


def connect_ro(path: Path = DB_PATH) -> sqlite3.Connection:
    if not path.exists():
        print(f"Database not found: {path}", file=sys.stderr)
        sys.exit(1)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def cmd_boot() -> None:
    if MEM_PATH.exists():
        mconn = connect_ro(MEM_PATH)
        print("=== AI_OS MENTAL STATE (aios_memory.db) ===")
        print("\n[Active Goals]")
        for r in mconn.execute("SELECT id, priority, status, title, notes FROM goals WHERE status IN ('active','blocked') ORDER BY priority, id"):
            print(f"  #{r['id']} (p{r['priority']} {r['status']}) {r['title']} :: {r['notes'] or ''}")
        print("\n[Collaboration Preferences]")
        for r in mconn.execute("SELECT key, value FROM preferences ORDER BY key"):
            print(f"  {r['key']}: {r['value']}")
        print("\n[Active Decisions]")
        for r in mconn.execute("SELECT topic, decision FROM decisions WHERE status='active' ORDER BY id"):
            print(f"  [{r['topic']}] {r['decision']}")
        print("\n[Key Machine Lessons]")
        for r in mconn.execute("SELECT domain, title, detail FROM lessons ORDER BY domain, id"):
            print(f"  [{r['domain']}] {r['title']}: {r['detail']}")
        print("\n[Recent Changes]")
        for r in mconn.execute("SELECT timestamp, area, summary FROM change_log ORDER BY id DESC LIMIT 6"):
            print(f"  {r['timestamp'][:16]} [{r['area']}] {r['summary']}")
        exps = mconn.execute("SELECT run_id, name, mode, status, duration_sec, metrics_json FROM experiments ORDER BY id DESC LIMIT 5").fetchall()
        if exps:
            print("\n[Recent Experiments]")
            for r in exps:
                print(f"  {r['run_id']} [{r['status']}/{r['mode']}] {r['name']} ({r['duration_sec']}s) {(r['metrics_json'] or '')[:120]}")
        jrows = mconn.execute("SELECT ts, state, summary, reflection FROM timeline_journal ORDER BY id DESC LIMIT 3").fetchall()
        if jrows:
            print("\n[Recent Continuity Journal]")
            for r in jrows:
                print(f"  {r['ts'][:16]} [{r['state']}] {r['summary'][:160]}")
                if r["reflection"]:
                    print(f"      -> {r['reflection'][:160]}")
        mconn.close()

    if DB_PATH.exists():
        kconn = connect_ro(DB_PATH)
        snap = kconn.execute("SELECT * FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
        print("\n=== LIVE TELEMETRY SNAPSHOT (os_knowledge.db) ===")
        if snap:
            print(f"  Captured: {snap['captured_at']} | Host: {snap['hostname']} | OS: {snap['os_pretty']} | Kernel: {snap['kernel_release']}")
        keys = ("cpu_model", "cpu_threads", "memory_total", "gpu_nvidia", "sched_ext", "iommu_group_count", "ufw_status", "pulse_server", "pacman_total")
        ph = ",".join("?" * len(keys))
        for r in kconn.execute(f"SELECT category, key, value FROM kv_facts WHERE key IN ({ph}) ORDER BY category, key", keys):
            print(f"  [{r['category']}] {r['key']}: {r['value']}")
        failed = kconn.execute("SELECT * FROM v_failed_units").fetchall()
        print(f"  Failed systemd units: {len(failed)}")
        kconn.close()


def cmd_overview(conn: sqlite3.Connection) -> None:
    snap = conn.execute("SELECT * FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
    if snap:
        print(f"Snapshot #{snap['id']} @ {snap['captured_at']} ({snap['duration_seconds']}s)")
        print(f"Host: {snap['hostname']} | OS: {snap['os_pretty']} | Kernel: {snap['kernel_release']}")
    print("\n--- Core Facts ---")
    for row in conn.execute("SELECT category, key, value FROM kv_facts ORDER BY category, key"):
        val = (row["value"] or "").replace("\n", " ")
        if len(val) > 140:
            val = val[:137] + "..."
        print(f"  [{row['category']}] {row['key']}: {val}")
    print("\n--- Storage ---")
    for row in conn.execute("SELECT * FROM v_storage_summary"):
        print(f"  {row['target']:25s} {row['fstype']:10s} {row['used_gib'] or 0:7.1f} / {row['size_gib'] or 0:7.1f} GiB ({row['use_pct'] or 0:4.0f}%) {row['subvol'] or ''}")
    print("\n--- Listening Ports ---")
    for row in conn.execute("SELECT * FROM v_listening_ports"):
        print(f"  {row['proto']:4s} {row['local_addr']}:{row['local_port']}  {row['process'] or ''}")
    print("\n--- Failed Units ---")
    failed = conn.execute("SELECT * FROM v_failed_units").fetchall()
    if not failed:
        print("  (none)")
    for row in failed:
        print(f"  [{row['scope']}] {row['unit']} ({row['active_state']}/{row['sub_state']}) - {row['description']}")


def cmd_search(conn: sqlite3.Connection, query: str, limit: int, etype: str | None) -> None:
    if etype:
        sql = """SELECT entity_type, entity_id, title, snippet(fts_index, 3, '[', ']', '...', 16) AS snip
                 FROM fts_index WHERE fts_index MATCH ? AND entity_type = ?
                 ORDER BY rank LIMIT ?"""
        rows = conn.execute(sql, (query, etype, limit)).fetchall()
    else:
        sql = """SELECT entity_type, entity_id, title, snippet(fts_index, 3, '[', ']', '...', 16) AS snip
                 FROM fts_index WHERE fts_index MATCH ?
                 ORDER BY rank LIMIT ?"""
        rows = conn.execute(sql, (query, limit)).fetchall()
    for r in rows:
        print(f"[{r['entity_type']}] {r['entity_id']} :: {r['title']}")
        if r["snip"]:
            print(f"    {r['snip'].replace(chr(10), ' ')}")


def cmd_recall(query: str, limit: int) -> None:
    mconn = connect_ro(MEM_PATH)
    rows = mconn.execute(
        """SELECT kind, ref_id, title, snippet(memory_fts, 3, '[', ']', '...', 20) AS snip
           FROM memory_fts WHERE memory_fts MATCH ? ORDER BY rank LIMIT ?""",
        (query, limit),
    ).fetchall()
    for r in rows:
        print(f"[{r['kind']}#{r['ref_id']}] {r['title']}")
        if r["snip"]:
            print(f"    {r['snip'].replace(chr(10), ' ')}")


def cmd_remember(args: argparse.Namespace) -> None:
    mconn = aios_memory.connect_rw()
    with mconn:
        if args.kind == "preference":
            aios_memory.set_preference(mconn, args.title, args.body, args.extra or "")
        elif args.kind == "decision":
            aios_memory.add_decision(mconn, args.title, args.body, args.extra or "", args.status or "active")
        elif args.kind == "lesson":
            aios_memory.add_lesson(mconn, args.domain or "general", args.title, args.body)
        elif args.kind == "change":
            aios_memory.add_change(mconn, args.domain or "general", args.title, [], args.body, args.extra or "")
        elif args.kind == "goal":
            aios_memory.upsert_goal(mconn, args.title, args.status or "active", args.priority, args.body)
        elif args.kind == "runbook":
            aios_memory.upsert_runbook(mconn, args.title, args.extra or args.title, args.body, bool(args.root))
        aios_memory.rebuild_fts(mconn)
    mconn.close()
    print(f"Saved {args.kind}: {args.title}")


def cmd_pkg(conn: sqlite3.Connection, pattern: str) -> None:
    like = f"%{pattern}%"
    rows = conn.execute(
        """SELECT name, version, repo, install_reason, is_foreign, ROUND(installed_size_bytes/1048576.0, 2) AS mb, description
           FROM packages WHERE name LIKE ? OR description LIKE ? ORDER BY install_reason DESC, name LIMIT 50""",
        (like, like),
    ).fetchall()
    for r in rows:
        tag = "AUR" if r["is_foreign"] else r["repo"]
        print(f"{r['name']} {r['version']} [{tag}, {r['install_reason']}, {r['mb']} MiB] - {r['description']}")


def cmd_owns(conn: sqlite3.Connection, target: str) -> None:
    if target.startswith("/"):
        rows = conn.execute("SELECT pkg_name, path FROM package_files WHERE path = ? LIMIT 30", (target.rstrip("/"),)).fetchall()
    else:
        rows = conn.execute("SELECT pkg_name, path FROM package_files WHERE basename = ? LIMIT 30", (target,)).fetchall()
    for r in rows:
        print(f"{r['pkg_name']}\t{r['path']}")


def cmd_gaps(conn: sqlite3.Connection) -> None:
    for r in conn.execute("SELECT * FROM v_access_gaps"):
        print(f"[{r['category']}] {r['target']} -> {r['reason']}")
        if r["suggested_sudo_cmd"]:
            print(f"    cmd: {r['suggested_sudo_cmd']}")


def cmd_sql(conn: sqlite3.Connection, sql: str) -> None:
    cur = conn.execute(sql)
    cols = [d[0] for d in cur.description] if cur.description else []
    rows = cur.fetchall()
    print(json.dumps([dict(zip(cols, r)) for r in rows], indent=2, default=str))


def main() -> int:
    p = argparse.ArgumentParser(description="Fast query & mental-state CLI for AI_OS")
    sub = p.add_subparsers(dest="cmd", required=True)
    bp = sub.add_parser("boot")
    bp.add_argument("--json", action="store_true", help="Emit unified session boot JSON packet")
    bp.add_argument("--no-telemetry", action="store_true")

    mind = sub.add_parser("mind")
    mind_sub = mind.add_subparsers(dest="mind_cmd", required=True)
    mb = mind_sub.add_parser("boot")
    mb.add_argument("--oneline", action="store_true")
    mb.add_argument("--json", action="store_true")
    mb.add_argument("--no-telemetry", action="store_true")
    sub.add_parser("overview")
    sub.add_parser("pulse")
    sub.add_parser("exp")
    sub.add_parser("journal")
    sub.add_parser("doctor")

    sp = sub.add_parser("search")
    sp.add_argument("query")
    sp.add_argument("--limit", type=int, default=25)
    sp.add_argument("--type", dest="etype", default=None)

    rp = sub.add_parser("recall")
    rp.add_argument("query")
    rp.add_argument("--limit", type=int, default=15)

    rem = sub.add_parser("remember")
    rem.add_argument("kind", choices=["preference", "decision", "lesson", "change", "goal", "runbook"])
    rem.add_argument("title")
    rem.add_argument("body")
    rem.add_argument("--domain", default=None)
    rem.add_argument("--extra", default=None)
    rem.add_argument("--status", default=None)
    rem.add_argument("--priority", type=int, default=50)
    rem.add_argument("--root", action="store_true")

    pp = sub.add_parser("pkg")
    pp.add_argument("pattern")
    op = sub.add_parser("owns")
    op.add_argument("target")
    sub.add_parser("gaps")
    sq = sub.add_parser("sql")
    sq.add_argument("query")
    sq.add_argument("--db", choices=["knowledge", "memory"], default="knowledge")

    args = p.parse_args()
    if args.cmd == "mind" and args.mind_cmd == "boot":
        import aios_mind

        sys.exit(
            aios_mind.run_boot(
                json_out=args.json,
                oneline=args.oneline,
                include_telemetry=not args.no_telemetry,
            )
        )
    if args.cmd == "boot":
        if getattr(args, "json", False):
            import aios_mind

            print(
                json.dumps(
                    aios_mind.build_enriched_packet(
                        include_telemetry=not getattr(args, "no_telemetry", False)
                    ),
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            cmd_boot()
    elif args.cmd == "pulse":
        import aios_telemetry
        aios_telemetry.cmd_pulse()
    elif args.cmd == "exp":
        mconn = connect_ro(MEM_PATH)
        for r in mconn.execute("SELECT run_id, name, mode, numa_policy, status, duration_sec, peak_rss_mb, metrics_json FROM experiments ORDER BY id DESC LIMIT 20"):
            print(f"{r['run_id']} [{r['status']}/{r['mode']}/numa={r['numa_policy']}] {r['name']} ({r['duration_sec']}s, {r['peak_rss_mb']}MiB)")
            if r["metrics_json"] and r["metrics_json"] != "{}":
                print(f"    {r['metrics_json']}")
        mconn.close()
    elif args.cmd == "journal":
        mconn = connect_ro(MEM_PATH)
        for r in mconn.execute("SELECT id, ts, window_hours, state, summary, reflection FROM timeline_journal ORDER BY id DESC LIMIT 20"):
            print(f"#{r['id']} {r['ts']} [{r['state']} | {r['window_hours']:g}h] {r['summary']}")
            if r["reflection"]:
                print(f"    Reflection: {r['reflection']}")
        mconn.close()
    elif args.cmd == "doctor":
        import aios_doctor
        sys.argv = ["aios_doctor"]
        return aios_doctor.main()
    elif args.cmd == "recall":
        cmd_recall(args.query, args.limit)
    elif args.cmd == "remember":
        cmd_remember(args)
    elif args.cmd == "overview":
        cmd_overview(connect_ro(DB_PATH))
    elif args.cmd == "search":
        cmd_search(connect_ro(DB_PATH), args.query, args.limit, args.etype)
    elif args.cmd == "pkg":
        cmd_pkg(connect_ro(DB_PATH), args.pattern)
    elif args.cmd == "owns":
        cmd_owns(connect_ro(DB_PATH), args.target)
    elif args.cmd == "gaps":
        cmd_gaps(connect_ro(DB_PATH))
    elif args.cmd == "sql":
        cmd_sql(connect_ro(MEM_PATH if args.db == "memory" else DB_PATH), args.query)
    return 0


if __name__ == "__main__":
    sys.exit(main())
