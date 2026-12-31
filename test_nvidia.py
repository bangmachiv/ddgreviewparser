#!/usr/bin/env python3
"""
Sanity test for NVIDIA NIM models + Kimi max_tokens probe.
Default reasoning modes:
  - VL (nvidia/nemotron-3.5-super-vl-120b-a12b): high
  - Kimi (moonshotai/kimi-k3.1-pro): low
  - Ultra (nvidia/nemotron-3-ultra-550b-a55b): none
"""

import argparse
import json
import os
import sys
import time
from openai import OpenAI

NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"

MODELS = {
    "vl": "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "kimi": "moonshotai/kimi-k3.1-pro",
    "ultra": "nvidia/nemotron-3-ultra-550b-a55b",
}


def get_client() -> OpenAI:
    key = os.environ.get("NVIDIA_API_KEY", "").strip()
    if not key:
        raise RuntimeError("Missing NVIDIA_API_KEY environment variable.")
    return OpenAI(base_url=NIM_BASE_URL, api_key=key, timeout=120.0)


def build_kwargs(model: str, effort: str, max_tokens: int, prompt: str) -> dict:
    kwargs = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "stream": False,
    }
    lower = model.lower()
    if "nemotron-3.5-super-vl" in lower:
        kwargs["reasoning_effort"] = effort  # high | low | none
    elif "kimi" in lower:
        kwargs["reasoning_effort"] = effort  # low | high | max
    elif "nemotron-3-ultra" in lower:
        kwargs["reasoning_effort"] = effort  # none | medium | high
        if effort == "none":
            kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
    return kwargs


def run_sanity_check(client: OpenAI, efforts: dict[str, str], max_tokens: int) -> bool:
    print("=== SANITY CHECK (3 MODELS) ===")
    all_ok = True

    for key, model in MODELS.items():
        effort = efforts[key]
        t0 = time.perf_counter()
        try:
            kwargs = build_kwargs(model, effort, max_tokens, "Reply with exactly: OK")
            resp = client.chat.completions.create(**kwargs)
            dt = time.perf_counter() - t0
            choice = resp.choices[0]
            content = (choice.message.content or "").strip()
            usage = resp.usage
            print(
                f"[PASS] {key} ({model}) effort={effort} max_tokens={max_tokens} "
                f"finish={choice.finish_reason} time={dt:.2f}s "
                f"tokens=(in={getattr(usage, 'prompt_tokens', None)}, out={getattr(usage, 'completion_tokens', None)}) "
                f"reply={content!r}"
            )
        except Exception as exc:
            dt = time.perf_counter() - t0
            all_ok = False
            print(f"[FAIL] {key} ({model}) effort={effort} max_tokens={max_tokens} time={dt:.2f}s err={exc}")

    return all_ok


def probe_kimi_max_tokens(client: OpenAI, effort: str, candidates: list[int]) -> None:
    print("\n=== KIMI MAX_TOKENS PROBE ===")
    model = MODELS["kimi"]
    results = []

    for cap in candidates:
        t0 = time.perf_counter()
        try:
            kwargs = build_kwargs(model, effort, cap, "Reply with one word: READY")
            resp = client.chat.completions.create(**kwargs)
            dt = time.perf_counter() - t0
            choice = resp.choices[0]
            rec = {
                "max_tokens": cap,
                "status": "ACCEPTED",
                "finish_reason": choice.finish_reason,
                "elapsed_s": round(dt, 2),
                "content": (choice.message.content or "").strip()[:80],
            }
            print(f"[ACCEPTED] max_tokens={cap} finish={choice.finish_reason} time={dt:.2f}s")
        except Exception as exc:
            dt = time.perf_counter() - t0
            rec = {
                "max_tokens": cap,
                "status": "REJECTED",
                "elapsed_s": round(dt, 2),
                "error": str(exc)[:300],
            }
            print(f"[REJECTED] max_tokens={cap} time={dt:.2f}s err={str(exc)[:200]}")
        results.append(rec)

    os.makedirs("logs", exist_ok=True)
    out_path = os.path.join("logs", "kimi_max_tokens_probe.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    print(f"Saved probe report to {out_path}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--vl-effort", default="high")
    parser.add_argument("--kimi-effort", default="low")
    parser.add_argument("--ultra-effort", default="none")
    parser.add_argument("--sanity-max-tokens", type=int, default=2048)
    parser.add_argument("--probe-kimi", action="store_true")
    parser.add_argument(
        "--probe-values",
        default="16384,32768,65536,131072,262144,1048576",
        help="Comma-separated max_tokens values to test on Kimi",
    )
    args = parser.parse_args()

    client = get_client()
    efforts = {
        "vl": args.vl_effort,
        "kimi": args.kimi_effort,
        "ultra": args.ultra_effort,
    }

    ok = run_sanity_check(client, efforts, args.sanity_max_tokens)

    if args.probe_kimi:
        candidates = [int(x.strip()) for x in args.probe_values.split(",") if x.strip()]
        probe_kimi_max_tokens(client, args.kimi_effort, candidates)

    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
