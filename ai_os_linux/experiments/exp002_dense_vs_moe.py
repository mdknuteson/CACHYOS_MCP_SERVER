#!/usr/bin/env python3
"""
Experiment #002: Dense 14B (qwen2.5:14b) vs MoE 30B-A3B (qwen3:30b-a3b)
on Dual Intel Xeon E5-2697A v4 + 251 GiB DDR4-2400 (NUMA-interleaved Ollama).

Measures warm-in-RAM prompt evaluation tok/s, token generation tok/s,
and cold/warm load duration directly from Ollama's native /api/generate telemetry.
"""

from __future__ import annotations

import json
import urllib.request

OLLAMA_URL = "http://127.0.0.1:11434/api/generate"
PROMPT = (
    "Explain in 5 concise technical bullet points how Mixture-of-Experts (MoE) "
    "architectures trade total RAM footprint for lower per-token memory bandwidth "
    "on dual-socket CPU servers."
)


def call_ollama(model: str, prompt: str, num_predict: int, think: bool | None = None) -> dict:
    payload: dict = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        "keep_alive": "20m",
        "options": {"temperature": 0.2, "num_predict": num_predict},
    }
    if think is not None:
        payload["think"] = think
    req = urllib.request.Request(
        OLLAMA_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        return json.loads(resp.read().decode("utf-8"))


def bench_model(model: str, think: bool | None = None) -> dict:
    # Warmup (loads into 251 GiB RAM)
    w = call_ollama(model, "Hi", num_predict=8, think=think)
    load_sec = round(w.get("load_duration", 0) / 1e9, 2)

    # Timed warm run
    r = call_ollama(model, PROMPT, num_predict=180, think=think)
    p_cnt = r.get("prompt_eval_count", 0)
    p_dur = r.get("prompt_eval_duration", 1) / 1e9
    e_cnt = r.get("eval_count", 0)
    e_dur = r.get("eval_duration", 1) / 1e9
    return {
        "load_sec": load_sec,
        "prompt_tokens": p_cnt,
        "prompt_tps": round(p_cnt / p_dur, 2) if p_dur > 0 else 0.0,
        "gen_tokens": e_cnt,
        "gen_tps": round(e_cnt / e_dur, 2) if e_dur > 0 else 0.0,
        "total_sec": round(r.get("total_duration", 0) / 1e9, 2),
        "sample_preview": (r.get("response") or "").strip()[:240],
    }


def main() -> None:
    dense = bench_model("qwen2.5:14b")
    moe = bench_model("qwen3:30b-a3b", think=False)
    speedup = round(moe["gen_tps"] / dense["gen_tps"], 2) if dense["gen_tps"] > 0 else 0.0
    metrics = {
        "dense_14b_gen_tps": dense["gen_tps"],
        "dense_14b_prompt_tps": dense["prompt_tps"],
        "dense_14b_load_sec": dense["load_sec"],
        "moe_30b_a3b_gen_tps": moe["gen_tps"],
        "moe_30b_a3b_prompt_tps": moe["prompt_tps"],
        "moe_30b_a3b_load_sec": moe["load_sec"],
        "moe_vs_dense_speedup_x": speedup,
    }
    print("=== DENSE 14B (qwen2.5:14b) ===")
    print(json.dumps(dense, indent=2))
    print("=== MoE 30B-A3B (qwen3:30b-a3b, think=False) ===")
    print(json.dumps(moe, indent=2))
    print("AIOS_METRICS:" + json.dumps(metrics))


if __name__ == "__main__":
    main()
