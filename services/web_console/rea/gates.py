"""Human approval gates, staging/revert scripts, CHANGES.md audit, prefs.yaml, and Tailscale-aware rate limiting."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from hw_ops import ALLOWED_AIOS_CTL_SUBCMDS, AIOS_CTL_BIN
from rea import CHANGES_PATH, PREFS_PATH, RATELIMIT_PATH, REA_DATA_DIR, STAGED_DIR, ensure_dirs, utc_now
from rea.media import venice_generate_image, venice_generate_video

DEFAULT_PREFS: dict[str, Any] = {
    "nsfw": True,
    "coverage": "explicit",
    "pin_seed_after_comp_pass": True,
    "negative_prompt_required": True,
    "default_negative_prompt": "extra fingers, fused fingers, deformed hands, mutated anatomy, blurry, watermark, lowres",
}

_GATES_LOCK = threading.Lock()


def _parse_scalar(val: str) -> Any:
    s = val.strip()
    if not s:
        return ""
    if s.lower() == "true":
        return True
    if s.lower() == "false":
        return False
    if s.lower() in ("null", "none", "~"):
        return None
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return s[1:-1]
    try:
        if "." in s:
            return float(s)
        return int(s)
    except ValueError:
        return s


def _dump_scalar(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if val is None:
        return "null"
    if isinstance(val, (int, float)):
        return str(val)
    s = str(val)
    if any(ch in s for ch in (":", "#", "\n", '"')) or s.lower() in ("true", "false", "null"):
        return json.dumps(s, ensure_ascii=False)
    return s


def load_prefs(prefs_path: Path | None = None) -> dict[str, Any]:
    """Load prefs.yaml (seeding spec defaults if absent). Also supports optional ~/.rea/prefs.yaml fallback."""
    ensure_dirs()
    path = prefs_path or PREFS_PATH
    if not path.is_file():
        home_override = Path.home() / ".rea" / "prefs.yaml"
        if home_override.is_file() and prefs_path is None:
            path = home_override
        else:
            save_prefs(DEFAULT_PREFS, prefs_path=path)
            return dict(DEFAULT_PREFS)

    out: dict[str, Any] = {}
    cur_list_key: str | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("- ") and cur_list_key:
            out.setdefault(cur_list_key, []).append(_parse_scalar(line[2:]))
            continue
        cur_list_key = None
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        key = k.strip()
        val = v.strip()
        if not val:
            out[key] = []
            cur_list_key = key
        else:
            out[key] = _parse_scalar(val)
    return out


def save_prefs(prefs: dict[str, Any], prefs_path: Path | None = None) -> Path:
    ensure_dirs()
    path = prefs_path or PREFS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# REA preferences (managed via approval-gated prefs.extract / prefs.schema)"]
    for k, v in prefs.items():
        if isinstance(v, list):
            lines.append(f"{k}:")
            for item in v:
                lines.append(f"  - {_dump_scalar(item)}")
        else:
            lines.append(f"{k}: {_dump_scalar(v)}")
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return path


def append_change(entry: str, changes_path: Path | None = None) -> Path:
    ensure_dirs()
    path = changes_path or CHANGES_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    with _GATES_LOCK:
        if not path.is_file():
            path.write_text("# REA CHANGES\n\n", encoding="utf-8")
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"- {utc_now()} {entry.strip()}\n")
    return path


def read_changes(limit: int = 80, changes_path: Path | None = None) -> str:
    path = changes_path or CHANGES_PATH
    if not path.is_file():
        return "# REA CHANGES\n"
    lines = path.read_text(encoding="utf-8").splitlines()
    if len(lines) > limit:
        return "\n".join(lines[:2] + lines[-limit:]) + "\n"
    return "\n".join(lines) + "\n"


def stage_gate(
    run_id: str,
    cls: str,
    dispatch: dict[str, Any],
    reason: str,
    question: str,
    proposal: dict[str, Any],
    revert_cmd: str,
    action_type: str,
    action_payload: dict[str, Any],
    staged_dir: Path | None = None,
) -> dict[str, Any]:
    """Stage staged/{id}.json and staged/{id}.revert.sh for human 1-click approve/reject."""
    ensure_dirs()
    sdir = staged_dir or STAGED_DIR
    sdir.mkdir(parents=True, exist_ok=True)
    clean_revert = (revert_cmd or "").strip()
    if not clean_revert or "\n" in clean_revert:
        raise ValueError("Human gate requires a single-sentence/single-line revert command")

    revert_path = sdir / f"{run_id}.revert.sh"
    revert_path.write_text(f"#!/usr/bin/env bash\nset -euo pipefail\n{clean_revert}\n", encoding="utf-8")
    os.chmod(revert_path, 0o700)

    record = {
        "id": run_id,
        "status": "pending",
        "created_at": utc_now(),
        "class": cls,
        "reason": reason,
        "question": question,
        "proposal": proposal,
        "revert_line": clean_revert,
        "revert_script": str(revert_path),
        "action_type": action_type,
        "action_payload": action_payload,
        "dispatch": {
            "class": dispatch.get("class"),
            "lane": dispatch.get("lane"),
            "route": dispatch.get("route"),
            "nsfw": dispatch.get("nsfw"),
            "packet": dispatch.get("packet"),
        },
    }
    json_path = sdir / f"{run_id}.json"
    json_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(json_path, 0o600)
    return record


def get_staged(run_id: str, staged_dir: Path | None = None) -> dict[str, Any] | None:
    sdir = staged_dir or STAGED_DIR
    safe_id = Path(run_id or "").name
    if not safe_id or safe_id != run_id:
        return None
    p = sdir / f"{safe_id}.json"
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def approve_gate(
    run_id: str,
    staged_dir: Path | None = None,
    prefs_path: Path | None = None,
    changes_path: Path | None = None,
    media_dir: Path | None = None,
) -> dict[str, Any]:
    """Approve and execute a staged gate action, recording the revert line in CHANGES.md."""
    sdir = staged_dir or STAGED_DIR
    rec = get_staged(run_id, staged_dir=sdir)
    if rec is None:
        raise FileNotFoundError(f"No staged gate found for id={run_id}")
    if rec.get("status") != "pending":
        raise ValueError(f"Gate {run_id} is already {rec.get('status')}")

    action_type = str(rec.get("action_type") or "ack")
    payload = dict(rec.get("action_payload") or {})
    exec_result: dict[str, Any] = {"ok": True}
    revert_line = str(rec.get("revert_line") or "")

    if action_type in ("prefs_update", "prefs_schema"):
        ppath = prefs_path or PREFS_PATH
        cur = load_prefs(prefs_path=ppath)
        backup_path = sdir / f"{run_id}.prefs.bak"
        if ppath.is_file():
            shutil.copy2(ppath, backup_path)
            os.chmod(backup_path, 0o600)
            revert_line = f"cp {shlex.quote(str(backup_path))} {shlex.quote(str(ppath))}"
            (sdir / f"{run_id}.revert.sh").write_text(
                f"#!/usr/bin/env bash\nset -euo pipefail\n{revert_line}\n",
                encoding="utf-8",
            )
            os.chmod(sdir / f"{run_id}.revert.sh", 0o700)
        updates = payload.get("updates") or {}
        if isinstance(updates, dict):
            cur.update(updates)
        save_prefs(cur, prefs_path=ppath)
        exec_result = {"ok": True, "prefs": cur, "backup": str(backup_path)}

    elif action_type == "tuning_execute":
        subargs = [str(x) for x in (payload.get("aios_ctl_args") or []) if str(x).strip()]
        if not subargs:
            exec_result = {"ok": True, "note": "No aios-ctl args supplied; recorded tuning approval."}
        else:
            subcmd = subargs[0]
            if subcmd not in ALLOWED_AIOS_CTL_SUBCMDS:
                raise ValueError(f"Blocked disallowed tuning.execute subcommand: {subcmd}")
            proc = subprocess.run(
                ["sudo", "-n", AIOS_CTL_BIN, *subargs],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            exec_result = {
                "ok": proc.returncode == 0,
                "rc": proc.returncode,
                "stdout": (proc.stdout or "")[:4000],
                "stderr": (proc.stderr or "")[:2000],
                "command": "sudo -n aios-ctl " + " ".join(subargs),
            }

    elif action_type == "media_generate":
        mkind = str(payload.get("kind") or "image").lower()
        prompt = str(payload.get("prompt") or "")
        negative = str(payload.get("negative_prompt") or "")
        if mkind == "video":
            media = venice_generate_video(
                prompt=prompt,
                negative_prompt=negative,
                model=payload.get("model"),
                ref_image_path=payload.get("ref_image_path"),
                duration=str(payload.get("duration") or "5s"),
                resolution=str(payload.get("resolution") or "720p"),
                aspect_ratio=str(payload.get("aspect_ratio") or "16:9"),
                media_dir=media_dir,
            )
        else:
            media = venice_generate_image(
                prompt=prompt,
                negative_prompt=negative,
                model=payload.get("model"),
                seed=payload.get("seed"),
                width=int(payload.get("width") or 1024),
                height=int(payload.get("height") or 1024),
                media_dir=media_dir,
            )
        revert_line = f"rm -f {shlex.quote(str(media['path']))}"
        (sdir / f"{run_id}.revert.sh").write_text(
            f"#!/usr/bin/env bash\nset -euo pipefail\n{revert_line}\n",
            encoding="utf-8",
        )
        os.chmod(sdir / f"{run_id}.revert.sh", 0o700)
        exec_result = {"ok": True, "media": media}

    rec["status"] = "approved"
    rec["approved_at"] = utc_now()
    rec["revert_line"] = revert_line
    rec["result"] = exec_result
    (sdir / f"{run_id}.json").write_text(json.dumps(rec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    append_change(
        f"APPROVE [{rec['class']}] id={run_id} ok={exec_result.get('ok')} revert=`{revert_line}`",
        changes_path=changes_path,
    )
    return {
        "ok": bool(exec_result.get("ok")),
        "id": run_id,
        "status": "approved",
        "class": rec["class"],
        "revert_line": revert_line,
        "result": exec_result,
    }


def reject_gate(
    run_id: str,
    reason: str,
    staged_dir: Path | None = None,
    changes_path: Path | None = None,
) -> dict[str, Any]:
    """Reject a staged gate. Requires a non-empty reason, logged directly into CHANGES.md."""
    clean_reason = " ".join((reason or "").strip().split())
    if not clean_reason:
        raise ValueError("Reject requires a non-empty {reason}")

    sdir = staged_dir or STAGED_DIR
    rec = get_staged(run_id, staged_dir=sdir)
    if rec is None:
        raise FileNotFoundError(f"No staged gate found for id={run_id}")
    if rec.get("status") != "pending":
        raise ValueError(f"Gate {run_id} is already {rec.get('status')}")

    rec["status"] = "rejected"
    rec["rejected_at"] = utc_now()
    rec["reject_reason"] = clean_reason
    (sdir / f"{run_id}.json").write_text(json.dumps(rec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    append_change(
        f"REJECT [{rec['class']}] id={run_id} reason={json.dumps(clean_reason, ensure_ascii=False)}",
        changes_path=changes_path,
    )
    return {
        "ok": True,
        "id": run_id,
        "status": "rejected",
        "class": rec["class"],
        "reason": clean_reason,
    }


class TailscaleRateLimiter:
    """Sliding-window per-client rate limiter aware of Tailscale Serve loopback proxying."""

    def __init__(
        self,
        max_requests: int = 120,
        window_sec: float = 60.0,
        state_path: Path | None = None,
    ) -> None:
        self.max_requests = max_requests
        self.window_sec = window_sec
        self.state_path = state_path or RATELIMIT_PATH
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}
        self._load()

    def _load(self) -> None:
        try:
            if self.state_path.is_file():
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    now = time.time()
                    for k, ts_list in data.items():
                        if isinstance(ts_list, list):
                            kept = [float(t) for t in ts_list if now - float(t) < self.window_sec]
                            if kept:
                                self._hits[str(k)] = kept
        except Exception:
            self._hits = {}

    def _persist(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._hits), encoding="utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(self.state_path)
        except Exception:
            pass

    @staticmethod
    def client_key(remote_addr: str, headers: Any) -> str:
        """Key on Tailscale-User-Login or X-Forwarded-For when proxied via 127.0.0.1/::1."""
        get_h = headers.get if hasattr(headers, "get") else (lambda k, d="": d)
        ts_user = str(get_h("Tailscale-User-Login") or get_h("tailscale-user-login") or "").strip()
        if ts_user:
            return f"ts:{ts_user}"
        peer = (remote_addr or "unknown").strip()
        if peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            xff = str(get_h("X-Forwarded-For") or get_h("x-forwarded-for") or "").strip()
            if xff:
                first_ip = xff.split(",")[0].strip()
                if first_ip:
                    return f"xff:{first_ip}"
        return f"ip:{peer}"

    def allow(self, remote_addr: str, headers: Any) -> tuple[bool, str, int]:
        key = self.client_key(remote_addr, headers)
        now = time.time()
        with self._lock:
            bucket = [t for t in self._hits.get(key, []) if now - t < self.window_sec]
            if len(bucket) >= self.max_requests:
                self._hits[key] = bucket
                retry_after = max(1, int(self.window_sec - (now - bucket[0])))
                return False, key, retry_after
            bucket.append(now)
            self._hits[key] = bucket
            self._persist()
            return True, key, 0
