#!/usr/bin/env python3
"""
Parallel NVIDIA NIM test for Nemotron 3.5 Super VL and Nemotron 3 Ultra:
  1. All reasoning-mode / chat_template_kwargs permutations (streaming + extreme logs)
  2. Permissible max_tokens probe (detects 400/422 errors AND silent clamping)
"""

import argparse
import builtins
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from openai import OpenAI

IST = ZoneInfo("Asia/Kolkata")
LOG_LOCK = threading.Lock()
NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"

MODELS = {
    "vl": "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "ultra": "nvidia/nemotron-3-ultra-550b-a55b",
}

REASONING_EFFORTS = {
    "vl": ["none", "low", "high"],
    "ultra": ["none", "medium", "high"],
}

# Permutations of extra_body thinking flags to test alongside reasoning_effort
THINKING_FLAGS = [
    ("no_extra", None),
    ("thinking_false", {"chat_template_kwargs": {"enable_thinking": False}}),
    ("thinking_true", {"chat_template_kwargs": {"enable_thinking": True}}),
]


def ts_now() -> str:
    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(IST)
    return f"{now_ist.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]} IST | {now_utc.strftime('%H:%M:%S.%f')[:-3]}Z"


def print(*args, **kwargs):
    kwargs["flush"] = True
    with LOG_LOCK:
        builtins.print(f"[{ts_now()}]", *args, **kwargs)


class RpmLimiter:
    """Thread-safe RPM limiter (default 40 RPM => 1.5s min spacing)."""

    def __init__(self, rpm: float):
        self.rpm = max(0.1, rpm)
        self.min_interval = 60.0 / self.rpm
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def acquire(self, label: str) -> None:
        with self._lock:
            now = time.monotonic()
            wait_s = max(0.0, self._next_allowed - now)
            slot_time = now + wait_s
            self._next_allowed = slot_time + self.min_interval
        if wait_s > 0:
            print(f"[RPM-WAIT] {label} rpm={self.rpm} slept={wait_s:.3f}s")
            time.sleep(wait_s)


def get_client(timeout_s: float) -> OpenAI:
    key = os.environ.get("NVIDIA_API_KEY", "").strip()
    if not key:
        raise RuntimeError("Missing NVIDIA_API_KEY environment variable.")
    masked = f"{key[:9]}...{key[-4:]}" if len(key) > 14 else "***"
    print(f"[INIT] base_url={NIM_BASE_URL} key={masked} timeout_s={timeout_s} max_retries=0")
    return OpenAI(base_url=NIM_BASE_URL, api_key=key, timeout=timeout_s, max_retries=0)


def stream_request(
    client: OpenAI,
    limiter: RpmLimiter,
    payload: dict,
    label: str,
    timeout_s: float,
    heartbeat_s: float,
) -> dict:
    limiter.acquire(label)
    print(f"[REQ-SEND] {label} payload={json.dumps(payload, ensure_ascii=False)}")

    t0 = time.perf_counter()
    scoped = client.with_options(timeout=timeout_s)
    stream = scoped.chat.completions.create(**payload)
    t_open = time.perf_counter()
    print(f"[REQ-OPEN] {label} open_s={t_open - t0:.3f}s")

    content_parts = []
    reasoning_parts = []
    r_chunks = 0
    c_chunks = 0
    empty_chunks = 0
    finish_reason = None
    first_chunk_at = None
    first_content_at = None
    last_chunk_at = t_open
    last_hb = t_open

    for chunk in stream:
        now = time.perf_counter()
        last_chunk_at = now
        if first_chunk_at is None:
            first_chunk_at = now
            print(f"[TTFC] {label} ttfc_s={now - t0:.3f}s")

        if not chunk.choices:
            empty_chunks += 1
        else:
            choice = chunk.choices[0]
            delta = choice.delta
            r_text = getattr(delta, "reasoning_content", None)
            if r_text:
                r_chunks += 1
                reasoning_parts.append(r_text)
            if delta.content:
                c_chunks += 1
                content_parts.append(delta.content)
                if first_content_at is None:
                    first_content_at = now
                    print(f"[TTFT] {label} ttft_s={now - t0:.3f}s")
            if choice.finish_reason:
                finish_reason = choice.finish_reason

        if now - last_hb >= heartbeat_s:
            print(
                f"[HEARTBEAT] {label} elapsed={now - t0:.2f}s idle={now - last_chunk_at:.2f}s "
                f"chunks=(r={r_chunks},c={c_chunks},empty={empty_chunks})"
            )
            last_hb = now

    t_end = time.perf_counter()
    content = "".join(content_parts).strip()
    reasoning = "".join(reasoning_parts).strip()
    return {
        "total_s": round(t_end - t0, 3),
        "open_s": round(t_open - t0, 3),
        "ttfc_s": round(first_chunk_at - t0, 3) if first_chunk_at else None,
        "ttft_s": round(first_content_at - t0, 3) if first_content_at else None,
        "reasoning_chunks": r_chunks,
        "content_chunks": c_chunks,
        "empty_chunks": empty_chunks,
        "reasoning_chars": len(reasoning),
        "content_chars": len(content),
        "finish_reason": finish_reason,
        "content": content[:120],
    }


def build_permutations(include_thinking_flags: bool) -> list[dict]:
    perms = []
    flag_choices = THINKING_FLAGS if include_thinking_flags else [("no_extra", None)]
    for key, model in MODELS.items():
        for effort in REASONING_EFFORTS[key]:
            for flag_name, extra_body in flag_choices:
                perms.append({
                    "key": key,
                    "model": model,
                    "effort": effort,
                    "flag_name": flag_name,
                    "extra_body": extra_body,
                })
    return perms


def run_permutations_parallel(
    client: OpenAI,
    limiter: RpmLimiter,
    perms: list[dict],
    max_tokens: int,
    timeout_s: float,
    heartbeat_s: float,
    max_workers: int,
) -> list[dict]:
    print(f"[PHASE-START] NEMOTRON_PERMS count={len(perms)} workers={max_workers} rpm={limiter.rpm}")
    t_phase = time.perf_counter()
    results = []

    def _job(idx_perm):
        idx, p = idx_perm
        label = f"perm[{idx}/{len(perms)}]:{p['key']}:{p['effort']}:{p['flag_name']}"
        payload = {
            "model": p["model"],
            "messages": [{"role": "user", "content": "Reply with exactly: OK"}],
            "max_tokens": max_tokens,
            "stream": True,
            "reasoning_effort": p["effort"],
        }
        if p["extra_body"] is not None:
            payload["extra_body"] = p["extra_body"]

        t0 = time.perf_counter()
        try:
            metrics = stream_request(client, limiter, payload, label, timeout_s, heartbeat_s)
            dt = time.perf_counter() - t0
            print(f"[PASS] {label} wall={dt:.3f}s finish={metrics['finish_reason']} reply={metrics['content']!r}")
            return {"idx": idx, **p, "status": "PASS", "wall_s": round(dt, 3), **metrics}
        except Exception as exc:
            dt = time.perf_counter() - t0
            print(f"[FAIL] {label} wall={dt:.3f}s err_type={type(exc).__name__} err={exc}")
            return {
                "idx": idx,
                **p,
                "status": "FAIL",
                "wall_s": round(dt, 3),
                "error_type": type(exc).__name__,
                "error": str(exc),
            }

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_job, item) for item in enumerate(perms, start=1)]
        for fut in as_completed(futs):
            results.append(fut.result())

    results.sort(key=lambda r: r["idx"])
    print(f"[PHASE-END] NEMOTRON_PERMS wall={time.perf_counter() - t_phase:.3f}s")
    return results


def run_max_tokens_probe_parallel(
    client: OpenAI,
    limiter: RpmLimiter,
    candidates: list[int],
    timeout_s: float,
    heartbeat_s: float,
    max_workers: int,
) -> list[dict]:
    jobs = []
    for key, model in MODELS.items():
        for cap in candidates:
            jobs.append((key, model, cap))

    print(f"[PHASE-START] MAX_TOKENS_PROBE jobs={len(jobs)} candidates={candidates} workers={max_workers}")
    t_phase = time.perf_counter()
    results = []

    def _job(idx_item):
        idx, (key, model, cap) = idx_item
        label = f"maxtok[{idx}/{len(jobs)}]:{key}:{cap}"
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": "Reply with one word: READY"}],
            "max_tokens": cap,
            "stream": True,
            "reasoning_effort": "none",
            "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
        }
        t0 = time.perf_counter()
        try:
            metrics = stream_request(client, limiter, payload, label, timeout_s, heartbeat_s)
            dt = time.perf_counter() - t0
            print(f"[ACCEPTED] {label} wall={dt:.3f}s finish={metrics['finish_reason']}")
            return {"idx": idx, "key": key, "model": model, "max_tokens": cap, "status": "ACCEPTED", "wall_s": round(dt, 3), **metrics}
        except Exception as exc:
            dt = time.perf_counter() - t0
            print(f"[REJECTED] {label} wall={dt:.3f}s err_type={type(exc).__name__} err={str(exc)[:300]}")
            return {
                "idx": idx,
                "key": key,
                "model": model,
                "max_tokens": cap,
                "status": "REJECTED",
                "wall_s": round(dt, 3),
                "error_type": type(exc).__name__,
                "error": str(exc),
            }

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_job, item) for item in enumerate(jobs, start=1)]
        for fut in as_completed(futs):
            results.append(fut.result())

    results.sort(key=lambda r: r["idx"])
    print(f"[PHASE-END] MAX_TOKENS_PROBE wall={time.perf_counter() - t_phase:.3f}s")
    return results


def main() -> None:
    t_run = time.perf_counter()
    parser = argparse.ArgumentParser()
    parser.add_argument("--perm-max-tokens", type=int, default=2048)
    parser.add_argument("--include-thinking-flags", action="store_true")
    parser.add_argument("--skip-perms", action="store_true")
    parser.add_argument("--skip-maxtok-probe", action="store_true")
    parser.add_argument(
        "--maxtok-candidates",
        default="1024,4096,16384,32768,65536,131072,262144,1048576",
    )
    parser.add_argument("--rpm-limit", type=float, default=40.0)
    parser.add_argument("--max-workers", type=int, default=6)
    parser.add_argument("--timeout-s", type=float, default=45.0)
    parser.add_argument("--heartbeat-s", type=float, default=2.0)
    args = parser.parse_args()

    print(f"[RUN-START] args={vars(args)}")
    client = get_client(timeout_s=args.timeout_s)
    limiter = RpmLimiter(rpm=args.rpm_limit)

    perm_results = []
    if not args.skip_perms:
        perms = build_permutations(include_thinking_flags=args.include_thinking_flags)
        perm_results = run_permutations_parallel(
            client, limiter, perms, args.perm_max_tokens, args.timeout_s, args.heartbeat_s, args.max_workers
        )

    maxtok_results = []
    if not args.skip_maxtok_probe:
        candidates = [int(x.strip()) for x in args.maxtok_candidates.split(",") if x.strip()]
        maxtok_results = run_max_tokens_probe_parallel(
            client, limiter, candidates, args.timeout_s, args.heartbeat_s, args.max_workers
        )

    os.makedirs("logs", exist_ok=True)
    report_path = os.path.join("logs", "nemotron_matrix_report.json")
    report = {
        "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_wall_s": round(time.perf_counter() - t_run, 3),
        "permutations": perm_results,
        "max_tokens_probe": maxtok_results,
    }
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)

    print(f"[RUN-END] total_wall={report['total_wall_s']}s report={report_path}")
    any_perm_fail = any(r["status"] != "PASS" for r in perm_results)
    if any_perm_fail:
        sys.exit(1)


if __name__ == "__main__":
    main()
