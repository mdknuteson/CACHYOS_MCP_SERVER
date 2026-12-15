# Auto LLM Router — Wants & Wrong

**Subject:** `aios-router.service` (`/mnt/nvme-fast/aicockpit/repo/services/ai_os/aios_router.py`, 801 lines)
**Config:** `/home/mknuteson/AI_OS/router_config.json` (identical to repo copy)
**Outcome DB:** `/mnt/nvme-fast/aicockpit/data/scratch/router.db` → `routing_events`
**Audited:** 2026-12-14 · live service, 4d uptime, 22.7M RSS
**Purpose:** the router is the spine of every agent on this box. These are the asks that make it *improve the operator* instead of just relaying bytes, and the defects that currently make it worse than a dumb pipe.

---

## PART 1 — WANTS (no ask too big)

Ordered by leverage. Nothing here is capped by effort or scope.

### A. Make routing *decide* instead of *guess*
1. **Wire `probe_provider` into `route_chat`.** It exists (line 184), it's called by `cmd_health` (573), `cmd_probe` (636) and the `/v1/models` handler (693) — and **never by the routing path**. Routing is a blind static chain. Probe-then-skip dead hops before spending a request on them.
2. **Score hops, don't order them.** Replace the fixed list with a ranker over `routing_events`: success rate, p50/p95 latency, recency, cost. The DB already has everything needed (`outcome`, `latency_ms`, `ts`, indexed on `provider,outcome`).
3. **Circuit breaker per provider.** `grok-fast` has 11 `unreachable` events and is still hop 3 of `auto`. Trip a provider after N consecutive failures, half-open after cooldown, and stop burning 21s on it.
4. **Local-first escalation ladder.** `local-gpu` answers in **108ms** and sits at hop 6. Try local, escalate to cloud only on `empty`/`timeout`/low-confidence. This is the single biggest latency win available.
5. **Confidence-gated escalation.** Treat `empty` and short/refusal outputs as soft failures and escalate, instead of returning them as `ok`.

### B. Make the router *honest* about time and money
6. **Real wall-clock deadline.** `urlopen(timeout=)` is a socket timeout, not a total budget — a trickling response blows straight through it (observed: 36s avg on an 18s cap). Wrap each hop in a hard deadline.
7. **Per-request budget.** Total ms and total tokens per request, enforced across the whole chain, not per hop.
8. **Spend + token accounting.** `routing_events` already stores `prompt_tokens`/`completion_tokens`/`tokens_per_sec`. Add cost-per-1k per provider and roll up daily spend per route.
9. **Retry with jitter and backoff** on `unreachable`/`http_error` before advancing the chain.

### C. Make the router *teach the operator*
10. **System-prompt injection layer.** The gateway extracts `sys_msg` (line 712) and uses it **only for triage** — it injects nothing on the normal path. Add a per-route persona/contract block so every agent inherits the Mack contract and the cold-start protocol automatically.
11. **Memory/RAG pre-fetch hook.** Before dispatch, pull `osq recall`/`osq search` hits for the prompt and prepend as context. The router becomes the retrieval chokepoint instead of every agent re-implementing it.
12. **Model capability registry.** Per-provider context window, tool-calling, vision, JSON-mode, uncensored flag. Route on capability requirements, not provider names.
13. **A/B eval harness.** Shadow-route a % of traffic to a challenger, score both, promote on evidence. Without this, chain order is folklore forever.
14. **Structured-output enforcement.** Native JSON mode where supported, schema validation + one repair retry where not.

### D. Make it *operable*
15. **Streaming.** No SSE path today; every response is buffered whole.
16. **Fail-open to local.** If every cloud hop dies, land on `local-*` rather than returning `ok:false`.
17. **Route aliases by agent role** (`triage`, `draft-review`, `council` are already half-wired at line ~693) so callers ask for a job, not a vendor.
18. **Config schema validation at load.** Reject unknown/misspelled keys loudly instead of silently ignoring them.
19. **Router self-telemetry** — success rate, p95, spend, breaker state on the Ops surface.
20. **Prompt cache / dedupe** for repeated identical system blocks.

---

## PART 2 — WRONG (defects, with evidence)

### Critical
1. **Health checks are dead code on the hot path.** `probe_provider` is never called by `route_chat`. Routing is blind.
2. **`local-gpu` is healthy and 38× faster than hop 1, and is hop 6.** 10/10 `ok` at **108ms avg**. `venice-fast` is hop 1 at **4157ms avg**. Every request pays ~4s for a provider that is 38× slower than the local one already running.
3. **`local-llama` sits in the `auto` chain while averaging 36s timeouts.** 9 `timeout` + 6 `empty` + 2 `unreachable` vs 3 `ok`. It is a net drag on the default route.
4. **The 18s local cap is not a deadline.** `call_provider` passes `timeout` to `urlopen` (line 62) — socket-level only. Timeouts recorded at 36s, 41s, 64s, 120s against an 18s cap.
5. **No circuit breaker.** `grok-fast` unreachable 11×, still hop 3. `venice-cloud` unreachable 4× at 93s avg, still in `deep`.

### Config rot
6. **Five dead config keys.** `max_rounds`, `max_continuations`, `round_warn`, `turn_max_sec`, `venice-llama` — **zero** references in 801 lines. Only `patch_rounds.py` (a patch script) reads `max_rounds`. They look like live tuning knobs and are not.
7. **`venice-llama` is not a provider.** It appears in `routing_events` (1 `ok`) but is absent from the 20-provider list. Phantom entry.
8. **`default_route: auto` with no fallback floor.** If the chain exhausts, the caller gets `ok:false` and empty text.
9. **No config validation.** Unknown keys load silently — which is exactly how #6 survived.

### Design
10. **`auto` is 8 hops with no cap.** Worst case is minutes of serial timeouts before failure.
11. **No streaming.** Buffered whole-response only.
12. **No cost awareness anywhere.** 20 providers, zero price data.
13. **No system-prompt injection at the gateway** — persona/contract must be re-sent by every caller or is lost.
14. **`empty` is not treated as failure.** Returned as `ok`, so a blank answer ends the chain.
15. **No jitter or backoff** — retries hammer in lockstep.

### Measurement
16. **98.1% `ok` is a vanity number.** It hides that local providers are **22 of 3862** events — **0.57%**. The local stack is effectively unused while being the fastest thing on the box.
17. **`venice-code` averages 12.6s and was used 298×.** Slow provider on a hot path with no latency gate.
18. **`routing_events` has no index on `outcome` or `route`** — only `ts` and `(provider,outcome)`. Ranker queries will table-scan.
19. **`local-moe` averages 32.9s on success** and 41s on timeout — in `gpu`, `tiny`, `deep` and `auto`.
20. **No per-request budget** — a single request can consume the full 90s `timeout_sec` per hop, 8 times.

---

## PART 3 — Instructions to feed the router

Concrete text, ready to drop into a per-route system block once WANTS #10 exists.

```
ROUTING CONTRACT
- Prefer the fastest healthy provider. Local before cloud unless the task needs
  vision, >32k context, or tool-calling.
- Probe before dispatch. Skip any provider with an open breaker.
- Hard deadline per request: 20s interactive, 90s batch. Escalate on breach.
- Treat empty, refusal, and <20-token answers as soft failures. Escalate.
- Never return ok:false while a local provider is healthy. Fail open to local.
- Log every hop with outcome, latency, tokens. No silent hops.
- On exhaustion, return the best partial plus the attempt trail.
```

```
OPERATOR CONTRACT (inject on every agent route)
- Cold start: `aios mind boot --oneline` on turn 1.
- Recall before probing: `osq search` / `osq recall` / `osq owns` before OS calls.
- Persist decisions immediately: `osq remember <kind> ...`.
- Never ingest secrets into either DB.
- Voice: Mack default. `work` = plain engineering. `wake me up` = caretaker.
- Verify before calling done. Read the error, adjust, three variants, then report.
```

---

## Immediate three

1. Move `local-gpu` to hop 1 of `auto`; demote `local-llama` out of `auto` until its timeout rate drops.
2. Call `probe_provider` at the top of `route_chat` and skip failures.
3. Replace the socket timeout with a wall-clock deadline.

Items 1–3 are ~40 lines and change the latency profile more than any scheduler swap.
