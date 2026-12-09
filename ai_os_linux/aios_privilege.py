#!/usr/bin/env python3
"""
aios_privilege.py - Sealed Linux account auth for AI_OS agents.

Stores wheel/su passwords in ~/.config/aios/secrets.env (mode 0600), same vault
as aios-keys. Never logs or prints secrets. Excluded from restic/Git per vault_config.

Usage:
  aios-priv status
  aios-priv set-linux-password <account>          # hidden prompt
  aios-priv set-linux-password <account> --stdin  # one line on stdin (no echo)
  aios-priv sudo -- <command...>                  # sudo -S for current user
  aios-priv as gemini -- <command...>             # su - gemini -c
  aios-priv collab -- <command...>                # newgrp ai-collab -c (SAS3008 writes)
"""

from __future__ import annotations

import argparse
import getpass
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from aios_keys import mask_val, read_env_file, write_env_file  # noqa: E402

LINUX_KEY = {
    "gemini": "LINUX_GEMINI_PASSWORD",
    "arkan": "LINUX_ARKAN_PASSWORD",
    "mknuteson": "LINUX_MKNUTESON_PASSWORD",
}

NOPASSWD_AIos_CTL = ("/usr/local/bin/aios-ctl", "/usr/local/bin/aios-refresh")


def linux_password(account: str) -> str | None:
    key = LINUX_KEY.get(account.lower())
    if not key:
        return None
    return read_env_file().get(key, "").strip() or None


def set_linux_password(account: str, password: str) -> None:
    key = LINUX_KEY.get(account.lower())
    if not key:
        raise SystemExit(f"Unknown account {account!r}; supported: {', '.join(sorted(LINUX_KEY))}")
    if not password:
        raise SystemExit("Refusing to store empty password.")
    data = read_env_file()
    data[key] = password
    write_env_file(data)


def status() -> None:
    data = read_env_file()
    print("=== AI_OS privilege vault (passwords in secrets.env only) ===")
    for acct, key in sorted(LINUX_KEY.items()):
        val = data.get(key, "")
        badge = "SET" if val else "---"
        print(f"  {acct:12s} {key:28s} [{badge}] {mask_val(val)}")


def run_sudo(argv: list[str]) -> int:
    if not argv:
        raise SystemExit("Usage: aios-priv sudo -- <command...>")
    if argv[0] in NOPASSWD_AIos_CTL:
        nopass = subprocess.run(["sudo", "-n", *argv])
        if nopass.returncode == 0:
            return 0
    user = os.environ.get("USER", "unknown")
    pw = linux_password(user)
    if pw:
        p = subprocess.run(
            ["sudo", "-S", "-p", "", *argv],
            input=pw + "\n",
            text=True,
        )
        return p.returncode
    raise SystemExit(
        f"No sealed password for user {user!r} ({LINUX_KEY.get(user.lower(), 'LINUX_<USER>_PASSWORD')}). "
        "Use `sudo -n aios-ctl ...` when enrolled, or `aios-priv set-linux-password`."
    )


def run_as(account: str, argv: list[str]) -> int:
    if not argv:
        raise SystemExit(f"Usage: aios-priv as {account} -- <command...>")
    pw = linux_password(account)
    if not pw:
        raise SystemExit(f"No sealed password for {account!r}; run: aios-priv set-linux-password {account}")
    import shlex

    script = " ".join(shlex.quote(a) for a in argv)
    p = subprocess.run(
        ["su", "-", account, "-c", script],
        input=pw + "\n",
        text=True,
    )
    return p.returncode


def run_collab(argv: list[str]) -> int:
    if not argv:
        raise SystemExit("Usage: aios-priv collab -- <command...>")
    import shlex

    script = " ".join(shlex.quote(a) for a in argv)
    return subprocess.run(["/usr/bin/newgrp", "ai-collab", "-c", script]).returncode


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS sealed privilege helper")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")

    st = sub.add_parser("set-linux-password")
    st.add_argument("account", choices=sorted(LINUX_KEY.keys()))
    st.add_argument("--stdin", action="store_true", help="Read single-line password from stdin (no TTY echo)")

    sud = sub.add_parser("sudo")
    sud.add_argument("rest", nargs=argparse.REMAINDER, help="After -- : command")

    asp = sub.add_parser("as")
    asp.add_argument("account", choices=sorted(LINUX_KEY.keys()))
    asp.add_argument("rest", nargs=argparse.REMAINDER)

    col = sub.add_parser("collab")
    col.add_argument("rest", nargs=argparse.REMAINDER)

    args = p.parse_args()

    if args.cmd == "status":
        status()
        return 0
    if args.cmd == "set-linux-password":
        if args.stdin:
            pw = sys.stdin.readline().rstrip("\n")
        else:
            pw = getpass.getpass(f"Password for {args.account} (hidden): ")
        set_linux_password(args.account, pw)
        print(f"Sealed {LINUX_KEY[args.account]} -> {mask_val(pw)}")
        return 0
    if args.cmd == "sudo":
        rest = args.rest
        if rest[:1] == ["--"]:
            rest = rest[1:]
        return run_sudo(rest)
    if args.cmd == "as":
        rest = args.rest
        if rest[:1] == ["--"]:
            rest = rest[1:]
        return run_as(args.account, rest)
    if args.cmd == "collab":
        rest = args.rest
        if rest[:1] == ["--"]:
            rest = rest[1:]
        return run_collab(rest)
    return 2


if __name__ == "__main__":
    sys.exit(main())