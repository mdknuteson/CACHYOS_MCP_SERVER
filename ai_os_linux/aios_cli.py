#!/usr/bin/env python3
"""
aios_cli.py - Top-level AI_OS CLI (`aios mind boot`, future subcommands).

Usage:
  aios mind boot [--oneline] [--json] [--no-telemetry]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

AI_OS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(AI_OS_DIR))


def main() -> int:
    p = argparse.ArgumentParser(prog="aios", description="AI_OS unified command surface")
    sub = p.add_subparsers(dest="domain", required=True)

    mind = sub.add_parser("mind", help="Session mental-state & ritual boot")
    mind_sub = mind.add_subparsers(dest="cmd", required=True)
    boot = mind_sub.add_parser("boot", help="Unified persona + telemetry ritual (default: brief text)")
    boot.add_argument("--oneline", action="store_true", help="Single-line agent turn-1 ritual")
    boot.add_argument("--json", action="store_true", help="Full enriched JSON packet")
    boot.add_argument("--no-telemetry", action="store_true")

    refl = mind_sub.add_parser("reflect", help="Append private interior thought (Mack ledger)")
    refl.add_argument("thought")
    refl.add_argument("--mood", default="neutral")
    refl.add_argument("--context", default="general")

    args = p.parse_args()
    if args.domain == "mind" and args.cmd == "boot":
        import aios_mind

        return aios_mind.run_boot(
            json_out=args.json,
            oneline=args.oneline,
            include_telemetry=not args.no_telemetry,
        )
    if args.domain == "mind" and args.cmd == "reflect":
        import aios_mack_interior

        aios_mack_interior.append_thought(args.thought, mood=args.mood, context=args.context)
        return 0
    p.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())