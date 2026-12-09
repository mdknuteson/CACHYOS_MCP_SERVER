#!/usr/bin/env python3
"""Patch antigravity engines.py: budget-aware agentic loop + forced wrap-up round."""
import sys
from pathlib import Path

p = Path("/home/arkan/antigravity-web-console/engines.py")
src = p.read_text(encoding="utf-8")
orig = src

# ---- Patch A: deadline + warn threshold config, right after max_continuations resolution
anchor_a = '''    if max_continuations is None:
        max_continuations = int(os.environ.get("AIOS_MAX_CONTINUATIONS") or cfg.get("max_continuations") or 4)
'''
add_a = anchor_a + '''    # Wall-clock ceiling for one turn (0 = off) and how many rounds early to warn the model.
    turn_max_sec = int(os.environ.get("AIOS_TURN_MAX_SEC") or cfg.get("turn_max_sec") or 0)
    budget_warn = int(os.environ.get("AIOS_ROUND_WARN") or cfg.get("round_warn") or 3)
    turn_deadline = (time.monotonic() + turn_max_sec) if turn_max_sec > 0 else 0.0
'''
assert src.count(anchor_a) == 1, "anchor A"
src = src.replace(anchor_a, add_a)

# ---- Patch B: deadline check at top of each round
anchor_b = '''            max_iters = max(1, int(max_rounds)) if agentic else 1
            for round_idx in range(max_iters):
                if cancel_ev.is_set():
'''
add_b = '''            max_iters = max(1, int(max_rounds)) if agentic else 1
            budget_warned = False
            deadline_hit = False
            for round_idx in range(max_iters):
                if turn_deadline and time.monotonic() > turn_deadline:
                    deadline_hit = True
                    break
                if cancel_ev.is_set():
'''
assert src.count(anchor_b) == 1, "anchor B"
src = src.replace(anchor_b, add_b)

# ---- Patch B2: emit the nudge once we are inside the warning window
anchor_b2 = '''                # Lock onto chosen_pname after round 0 if possible, otherwise walk candidate chain
                round_candidates = _ordered_chain(stream_candidates, chosen_pname or sticky_provider)
'''
add_b2 = '''                rounds_left = max_iters - round_idx
                if agentic and not budget_warned and rounds_left <= max(1, budget_warn):
                    budget_warned = True
                    convo.append(
                        {
                            "role": "user",
                            "content": (
                                f"BUDGET: {rounds_left} tool round(s) left in this turn. Stop opening new work. "
                                "Finish the current step, verify it, then emit report_task_state with state=done "
                                "and a summary - or state `BLOCKED: <reason>` if it cannot be finished."
                            ),
                        }
                    )
                    yield ("phase", {"phase": "thinking", "detail": f"Budget warning: {rounds_left} round(s) left - wrapping up"})

                # Lock onto chosen_pname after round 0 if possible, otherwise walk candidate chain
                round_candidates = _ordered_chain(stream_candidates, chosen_pname or sticky_provider)
'''
assert src.count(anchor_b2) == 1, "anchor B2"
src = src.replace(anchor_b2, add_b2)

# ---- Patch C: replace silent guillotine with a forced wrap-up round (tools off)
anchor_c = '''            # Exhausted max_iters in agentic mode
            if chosen_pname:
                full_out = "".join(assembled_all) or f"Reached maximum tool iterations ({max_iters}) for this turn."
                _save_session("done", chosen_pname, chosen_model, blocked="max_rounds reached")
'''
add_c = '''            # Exhausted max_iters (or wall clock) in agentic mode -> one final tools-off wrap-up round
            if chosen_pname:
                why = "wall-clock ceiling" if deadline_hit else f"maximum tool iterations ({max_iters})"
                if agentic:
                    yield ("phase", {"phase": "thinking", "detail": f"Budget exhausted ({why}) - forcing wrap-up summary"})
                    convo.append(
                        {
                            "role": "user",
                            "content": (
                                f"Tool budget exhausted ({why}). No more tool calls. In plain prose: what is DONE and "
                                "verified, what is left, and the exact next command. Then emit report_task_state."
                            ),
                        }
                    )
                    try:
                        wp = by_name.get(chosen_pname) or {}
                        if wp:
                            assembled_all.append("\\n\\n")
                            yield ("delta", {"text": "\\n\\n"})
                            for kind, val in _stream_openai_compat(
                                wp, convo, active, timeout=min(timeout, 90), tools=None
                            ):
                                if kind == "delta":
                                    assembled_all.append(val)
                                    yield ("delta", {"text": val})
                    except Exception as exc:  # wrap-up is best-effort
                        stream_errors.append(f"wrap-up: {exc}")
                full_out = "".join(assembled_all) or f"Reached {why} for this turn."
                _save_session("done", chosen_pname, chosen_model, blocked=f"budget exhausted: {why}")
'''
assert src.count(anchor_c) == 1, "anchor C"
src = src.replace(anchor_c, add_c)

if src == orig:
    sys.exit("no changes applied")
p.write_text(src, encoding="utf-8")
print("patched OK")
