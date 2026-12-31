#!/usr/bin/env python3
"""
Parallel NVIDIA NIM sanity test + Kimi max_tokens probe (reasoning OFF / lowest).
- VL (nvidia/nemotron-3.5-super-vl-120b-a12b): none (enable_thinking=False)
- Kimi (moonshotai/kimi-k3.1-pro): low
- Ultra (nvidia/nemotron-3-ultra-550b-a55b): none (enable_thinking=False)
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


def ts_now() -> str:
    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(IST)
    return f"{now_ist.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]} IST | {now_utc.strftime('%H:%M:%S.%f')[:-3]}Z"


def print(*args, **kwargs):
    kwargs["flush"] = True
    with LOG_LOCK:
        builtins.print(f"[{ts_now()}]", *args, **kwargs)


NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"

MODELS = {
    "vl": "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "kimi": "moonshotai/kimi-k3.1-pro",
    "ultra": "nvidia/nemotron-3-ultra-550b-a55b",
}


class RpmLimiter:
    """Thread-safe RPM pacer (default 40 RPM => 1.5s min interval between starts)."""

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
            print(f"[RPM-WAIT] {label} rpm_limit={self.rpm} slept={wait_s:.3f}s")
            time.sleep(wait_s)


def get_client(timeout_s: float) -> OpenAI:
    key = os.environ.get("NVIDIA_API_KEY", "").strip()
    if not key:
        raise RuntimeError("Missing NVIDIA_API_KEY environment variable.")
    masked = f"{key[:9]}...{key[-4:]}" if len(key) > 14 else "***"
    print(f"[INIT] base_url={NIM_BASE_URL} key={masked} timeout_s={timeout_s}")
    return OpenAI(base_url=NIM_BASE_URL, api_key=key, timeout=timeout_s)


def build_kwargs(model: str, effort: str, max_tokens: int, prompt: str) -> dict:
    kwargs = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "stream": True,
    }
    lower = model.lower()
    if "nemotron-3.5-super-vl" in lower:
        kwargs["reasoning_effort"] = effort
        kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
    elif "kimi" in lower:
        kwargs["reasoning_effort"] = effort  # low | high | max
    elif "nemotron-3-ultra" in lower:
        kwargs["reasoning_effort"] = effort
        kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
    return kwargs


def stream_chat_parallel(
    client: OpenAI,
    limiter: RpmLimiter,
    kwargs: dict,
    label: str,
    timeout_s: float,
    heartbeat_s: float,
) -> dict:
    """Paced by RPM limiter, then streams SSE chunks with live heartbeats & inline deltas."""
    limiter.acquire(label)
    print(f"[REQ-SEND] {label} payload={json.dumps(kwargs, ensure_ascii=False)}")

    t_start = time.perf_counter()
    scoped_client = client.with_options(timeout=timeout_s)
    stream = scoped_client.chat.completions.create(**kwargs)
    t_after_create = time.perf_counter()
    print(f"[REQ-OPEN] {label} stream_opened_in={t_after_create - t_start:.3f}s")

    content_parts = []
    reasoning_parts = []
    reasoning_chunks = 0
    content_chunks = 0
    empty_chunks = 0
    finish_reason = None
    first_chunk_at = None
    first_reasoning_at = None
    first_content_at = None
    last_chunk_at = t_after_create
    last_heartbeat = t_after_create

    for chunk in stream:
        now = time.perf_counter()
        gap_ms = (now - last_chunk_at) * 1000.0
        last_chunk_at = now

        if first_chunk_at is None:
            first_chunk_at = now
            print(f"[TTFC] {label} first_chunk_at={now - t_start:.3f}s")

        if not chunk.choices:
            empty_chunks += 1
            if gap_ms >= 2000.0:
                print(f"[CHUNK-GAP] {label} empty_choices gap={gap_ms:.0f}ms elapsed={now - t_start:.3f}s")
        else:
            choice = chunk.choices[0]
            delta = choice.delta

            reasoning = getattr(delta, "reasoning_content", None)
            if reasoning:
                reasoning_chunks += 1
                reasoning_parts.append(reasoning)
                if first_reasoning_at is None:
                    first_reasoning_at = now
                    print(f"[TTFR] {label} first_reasoning_at={now - t_start:.3f}s")

            if delta.content:
                content_chunks += 1
                content_parts.append(delta.content)
                if first_content_at is None:
                    first_content_at = now
                    print(f"[TTFT] {label} first_content_at={now - t_start:.3f}s")
                print(f"[STREAM-DELTA] {label} +{len(delta.content)}c {delta.content!r}")

            if choice.finish_reason:
                finish_reason = choice.finish_reason
                print(
                    f"[FINISH-CHUNK] {label} finish_reason={finish_reason} "
                    f"elapsed={now - t_start:.3f}s r={reasoning_chunks} c={content_chunks}"
                )

        if now - last_heartbeat >= heartbeat_s:
            print(
                f"[HEARTBEAT] {label} elapsed={now - t_start:.2f}s idle={now - last_chunk_at:.2f}s "
                f"chunks=(r={reasoning_chunks},c={content_chunks},empty={empty_chunks})"
            )
            last_heartbeat = now

    t_end = time.perf_counter()
    content = "".join(content_parts).strip()
    reasoning_text = "".join(reasoning_parts).strip()

    metrics = {
        "total_s": round(t_end - t_start, 3),
        "open_s": round(t_after_create - t_start, 3),
        "ttfc_s": round(first_chunk_at - t_start, 3) if first_chunk_at else None,
        "ttfr_s": round(first_reasoning_at - t_start, 3) if first_reasoning_at else None,
        "ttft_s": round(first_content_at - t_start, 3) if first_content_at else None,
        "reasoning_chunks": reasoning_chunks,
        "content_chunks": content_chunks,
        "empty_chunks": empty_chunks,
        "reasoning_chars": len(reasoning_text),
        "content_chars": len(content),
        "finish_reason": finish_reason,
        "content": content,
    }
    print(f"[STREAM-DONE] {label} metrics={json.dumps(metrics, ensure_ascii=False)}")
    return metrics


def run_sanity_parallel(
    client: OpenAI,
    limiter: RpmLimiter,
    efforts: dict[str, str],
    max_tokens: int,
    timeout_s: float,
    heartbeat_s: float,
    max_workers: int,
) -> tuple[bool, list[dict]]:
    print(f"[PHASE-START] SANITY_PARALLEL workers={max_workers} rpm={limiter.rpm} efforts={efforts}")
    t_phase = time.perf_counter()
    records = []
    all_ok = True

    def _task(idx_key_model):
        idx, key, model = idx_key_model
        effort = efforts[key]
        label = f"sanity[{idx}/3]:{key}:{effort}"
        t0 = time.perf_counter()
        try:
            kwargs = build_kwargs(model, effort, max_tokens, "Reply with exactly: OK")
            metrics = stream_chat_parallel(client, limiter, kwargs, label, timeout_s, heartbeat_s)
            dt = time.perf_counter() - t0
            print(f"[PASS] {label} wall={dt:.3f}s reply={metrics['content']!r}")
            return {"call": idx, "key": key, "model": model, "effort": effort, "status": "PASS", "wall_s": round(dt, 3), **metrics}
        except Exception as exc:
            dt = time.perf_counter() - t0
            print(f"[FAIL] {label} wall={dt:.3f}s err_type={type(exc).__name__} err={exc}")
            return {
                "call": idx,
                "key": key,
                "model": model,
                "effort": effort,
                "status": "FAIL",
                "wall_s": round(dt, 3),
                "error_type": type(exc).__name__,
                "error": str(exc),
            }

    tasks = [(i + 1, k, m) for i, (k, m) in enumerate(MODELS.items())]
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_task, t) for t in tasks]
        for fut in as_completed(futures):
            rec = fut.result()
            records.append(rec)
            if rec["status"] != "PASS":
                all_ok = False

    records.sort(key=lambda r: r["call"])
    print(f"[PHASE-END] SANITY_PARALLEL all_ok={all_ok} phase_wall={time.perf_counter() - t_phase:.3f}s")
    return all_ok, records


def probe_kimi_parallel(
    client: OpenAI,
    limiter: RpmLimiter,
    effort: str,
    candidates: list[int],
    timeout_s: float,
    heartbeat_s: float,
    max_workers: int,
) -> list[dict]:
    print(f"[PHASE-START] KIMI_PROBE_PARALLEL candidates={candidates} effort={effort} workers={max_workers}")
    t_phase = time.perf_counter()
    model = MODELS["kimi"]
    results = []

    def _task(idx_cap):
        idx, cap = idx_cap
        label = f"probe[{idx}/{len(candidates)}]:kimi:{cap}:{effort}"
        t0 = time.perf_counter()
        try:
            kwargs = build_kwargs(model, effort, cap, "Reply with one word: READY")
            metrics = stream_chat_parallel(client, limiter, kwargs, label, timeout_s, heartbeat_s)
            dt = time.perf_counter() - t0
            print(f"[ACCEPTED] {label} wall={dt:.3f}s finish={metrics['finish_reason']}")
            return {"call": idx, "max_tokens": cap, "effort": effort, "status": "ACCEPTED", "wall_s": round(dt, 3), **metrics}
        except Exception as exc:
            dt = time.perf_counter() - t0
            print(f"[REJECTED] {label} wall={dt:.3f}s err_type={type(exc).__name__} err={str(exc)[:300]}")
            return {
                "call": idx,
                "max_tokens": cap,
                "effort": effort,
                "status": "REJECTED",
                "wall_s": round(dt, 3),
                "error_type": type(exc).__name__,
                "error": str(exc),
            }

    tasks = list(enumerate(candidates, start=1))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_task, t) for t in tasks]
        for fut in as_completed(futures):
            results.append(fut.result())

    results.sort(key=lambda r: r["call"])
    os.makedirs("logs", exist_ok=True)
    out_path = os.path.join("logs", "kimi_max_tokens_probe.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    print(f"[PHASE-END] KIMI_PROBE_PARALLEL saved={out_path} phase_wall={time.perf_counter() - t_phase:.3f}s")
    return results


def main() -> None:
    t_run = time.perf_counter()
    parser = argparse.ArgumentParser()
    parser.add_argument("--vl-effort", default="none")
    parser.add_argument("--kimi-effort", default="low")
    parser.add_argument("--ultra-effort", default="none")
    parser.add_argument("--sanity-max-tokens", type=int, default=2048)
    parser.add_argument("--timeout-s", type=float, default=60.0)
    parser.add_argument("--heartbeat-s", type=float, default=2.0)
    parser.add_argument("--rpm-limit", type=float, default=40.0)
    parser.add_argument("--max-workers", type=int, default=6)
    parser.add_argument("--probe-kimi", action="store_true")
    parser.add_argument(
        "--probe-values",
        default="16384,32768,65536,131072,262144,1048576",
        help="Comma-separated max_tokens values to probe on Kimi",
    )
    args = parser.parse_args()

    print(f"[RUN-START] args={vars(args)}")
    client = get_client(timeout_s=args.timeout_s)
    limiter = RpmLimiter(rpm=args.rpm_limit)
    efforts = {
        "vl": args.vl_effort,
        "kimi": args.kimi_effort,
        "ultra": args.ultra_effort,
    }

    ok, sanity_records = run_sanity_parallel(
        client,
        limiter,
        efforts,
        args.sanity_max_tokens,
        timeout_s=args.timeout_s,
        heartbeat_s=args.heartbeat_s,
        max_workers=args.max_workers,
    )

    probe_records = []
    if args.probe_kimi:
        candidates = [int(x.strip()) for x in args.probe_values.split(",") if x.strip()]
        probe_records = probe_kimi_parallel(
            client,
            limiter,
            args.kimi_effort,
            candidates,
            timeout_s=args.timeout_s,
            heartbeat_s=args.heartbeat_s,
            max_workers=args.max_workers,
        )

    os.makedirs("logs", exist_ok=True)
    report_path = os.path.join("logs", "test_nvidia_report.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "finished_at_utc": datetime.now(timezone.utc).isoformat(),
                "total_wall_s": round(time.perf_counter() - t_run, 3),
                "sanity_ok": ok,
                "sanity": sanity_records,
                "kimi_probe": probe_records,
            },
            f,
            indent=2,
            ensure_ascii=False,
        )
    print(f"[RUN-END] total_wall={time.perf_counter() - t_run:.3f}s sanity_ok={ok} report={report_path}")

    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
