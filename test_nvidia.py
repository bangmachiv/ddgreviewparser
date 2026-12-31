#!/usr/bin/env python3
"""
English-only parallel burst test on NVIDIA NIM (1 clean_title per request):
  - Sends ONLY two variables to the LLM: movie_name and clean_title
  - Skips Hindi / non-English script strings locally BEFORE scheduling
  - Fires up to --burst-per-model (default 20) simultaneous calls per model per wave
    (20 Ultra + 20 VL = 40 simultaneous calls). If <= 20 English items, runs 1 wave only.
    If > 20 English items, fires subsequent waves --wave-delay-s (65s) after prior trigger.
  - Defaults:
      * reasoning_effort="high", enable_thinking=True
      * VL:    max_tokens=1000000 (10L), reasoning_budget=100000 (1L)
      * Ultra: max_tokens=1000000 (10L), reasoning_budget=30000  (30k)
  - Live unbuffered streaming logs with IST|UTC timestamps and 3s heartbeats.
"""

import argparse
import builtins
import json
import os
import re
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
from openai import APIStatusError, OpenAI

IST = ZoneInfo("Asia/Kolkata")
LOG_LOCK = threading.Lock()
NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"

MODELS = {
    "ultra": "nvidia/nemotron-3-ultra-550b-a55b",
    "vl": "nvidia/nemotron-3.5-super-vl-120b-a12b",
}

MOVIE_NAME = "Bhai Tera Star Hai"

# Local-only publisher label (used only for logs/summary table) paired with clean_title.
CLEAN_TITLES = [
    ("Amar Ujala", "राघव जुयाल की कॉमेडी ने दिया सिरदर्द, दो घंटे तक दर्शकों के धैर्य की हुई परीक्षा"),
    ("Bollywood Hungama", "BHAI TERA STAR HAI is a chaotic and unfunny comedy"),
    ("Cinema Express", "Too wacky for its own good"),
    ("Dainik Bhaskar", "कहानी में दम नहीं, कॉमेडी में हंसी नहीं, राघव जुयाल की पहली सोलो लीड ने किया सिरदर्द"),
    ("Dainik Jagran", "कॉमेडी के नाम पर फूहड़ता, बेकार कहानी... राघव जुयाल से नहीं थी ऐसी उम्मीद!"),
    ("Filmfare", "A Bumbling Comedy of Errors"),
    ("Free Press Journal", "Did Raghav Juyal’s Big Leap Into Solo Superstardom Just Turn Into Superstar-Doom?"),
    ("Hindustan Times", "This Raghav Juyal-Sanjay Kapoor comedy film leaves you asking... 'Why?'"),
    ("India Today", "The only star was Vijay Deverakonda in Vijay Sales ad"),
    ("Koimoi", "Raghav Juyal's Film Is Unfunny, Aimless & Pointless!"),
    ("Mid-Day", "Raghav Juyal’s comic timing can’t save this film"),
    ("Moneycontrol", "Raghav Juyal leads a comedy where the jokes need their own rescue mission"),
    ("Movie Talkies", "A painful blow to filmmaking standards"),
    ("Navbharat Times", "लाउड कॉमेडी और लचर स्‍क्रीनप्‍ले, 'स्टार' नहीं बन पाए राघव जुयाल"),
    ("NDTV", "Raghav Juyal Shines, But The Comedy Falls Flat"),
    ("News18 Showsha", "Raghav Juyal Is On Fire But This Slapstick Comedy Runs Out of Steam Too Soon"),
    ("Rediff.com", "Raghav Juyal's Film Is Absurd"),
    ("Scroll.in", "Pointless comedy strains patience levels"),
    ("The Federal", "Raghav Juyal's comedy promises a lot, delivers little"),
    ("The Indian Express", "Raghav Juyal film is a comedy with scant laughs"),
    ("The Times of India", "A nightmare of a comedy that drags on"),
    ("The Tribune", "More madness than amusement"),
]

# Devanagari + major Indic & Perso-Arabic script ranges (skipped locally, never sent to LLM)
NON_ENGLISH_SCRIPT_RE = re.compile(
    r"[\u0900-\u097F\u0980-\u09FF\u0A00-\u0A7F\u0A80-\u0AFF"
    r"\u0B00-\u0B7F\u0B80-\u0BFF\u0C00-\u0C7F\u0C80-\u0CFF"
    r"\u0D00-\u0D7F\u0600-\u06FF]"
)


def is_non_english_script(text: str) -> bool:
    return bool(NON_ENGLISH_SCRIPT_RE.search(text or ""))


def ts_now() -> str:
    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(IST)
    return f"{now_ist.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]} IST | {now_utc.strftime('%H:%M:%S.%f')[:-3]}Z"


def print(*args, **kwargs):
    kwargs["flush"] = True
    with LOG_LOCK:
        builtins.print(f"[{ts_now()}]", *args, **kwargs)


def get_client(timeout_s: float, pool_size: int) -> OpenAI:
    key = os.environ.get("NVIDIA_API_KEY", "").strip()
    if not key:
        raise RuntimeError("Missing NVIDIA_API_KEY environment variable.")
    masked = f"{key[:9]}...{key[-4:]}" if len(key) > 14 else "***"
    http_client = httpx.Client(
        limits=httpx.Limits(max_connections=pool_size, max_keepalive_connections=pool_size),
        timeout=httpx.Timeout(timeout_s, connect=15.0),
    )
    print(f"[INIT] base_url={NIM_BASE_URL} key={masked} timeout_s={timeout_s} pool={pool_size} sdk_max_retries=0")
    return OpenAI(
        base_url=NIM_BASE_URL,
        api_key=key,
        http_client=http_client,
        timeout=timeout_s,
        max_retries=0,
    )


def build_single_prompt(movie_name: str, clean_title: str) -> str:
    return (
        "Normalize this English movie review headline into clean sentence case.\n"
        "Rules:\n"
        "1. Capitalize only the first word and proper nouns (people, movie titles, brands, places).\n"
        "2. Fix ALL-CAPS movie names (e.g., 'BHAI TERA STAR HAI' -> 'Bhai Tera Star Hai') and Title Case headlines.\n"
        "3. Do not rewrite, shorten, or alter wording—only normalize casing.\n"
        '4. Return ONLY valid JSON with schema: {"normalized_title": "..."}.\n\n'
        + json.dumps({"movie_name": movie_name, "clean_title": clean_title}, ensure_ascii=False)
    )


def parse_json_output(raw: str) -> dict | None:
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def percentile(vals: list[float], pct: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    k = (len(s) - 1) * (pct / 100.0)
    f = int(k)
    c = min(f + 1, len(s) - 1)
    if f == c:
        return round(s[f], 3)
    return round(s[f] + (s[c] - s[f]) * (k - f), 3)


def run_job(
    client: OpenAI,
    job: dict,
    barrier: threading.Barrier,
    t_run_start: float,
    model_limits: dict,
    timeout_s: float,
    heartbeat_s: float,
    retries_5xx: int,
) -> dict:
    wave = job["wave"]
    key = job["key"]
    model = job["model"]
    idx = job["idx"]
    en_pos = job["en_pos"]
    en_total = job["en_total"]
    pub_label = job["pub_label"]
    clean_title = job["clean_title"]
    max_tokens = model_limits[key]["max_tokens"]
    reasoning_budget = model_limits[key]["reasoning_budget"]
    base_label = f"W{wave}:{key}[en {en_pos:02d}/{en_total} | #{idx + 1:02d}]:{pub_label}"

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": build_single_prompt(MOVIE_NAME, clean_title)}],
        "max_tokens": max_tokens,
        "stream": True,
        "reasoning_effort": "high",
        "extra_body": {
            "chat_template_kwargs": {
                "enable_thinking": True,
                "reasoning_budget": reasoning_budget,
            }
        },
    }

    # Synchronize simultaneous wave start ONCE before any retry loop
    try:
        barrier.wait(timeout=20.0)
    except threading.BrokenBarrierError:
        pass

    max_attempts = max(1, retries_5xx + 1)
    last_exc = None
    last_status_code = None
    t_first_send = time.perf_counter()
    first_sent_offset_s = round(t_first_send - t_run_start, 3)

    for attempt in range(1, max_attempts + 1):
        label = base_label if max_attempts == 1 else f"{base_label}:try{attempt}/{max_attempts}"
        t0 = time.perf_counter()
        sent_offset_s = round(t0 - t_run_start, 3)
        print(
            f"[REQ-SEND] {label} t+{sent_offset_s:.3f}s "
            f"max_tokens={max_tokens} reasoning_budget={reasoning_budget}"
        )

        try:
            scoped = client.with_options(timeout=timeout_s)
            stream = scoped.chat.completions.create(**payload)
            t_open = time.perf_counter()
            open_s = t_open - t0
            print(f"[REQ-OPEN] {label} open_s={open_s:.3f}s")

            content_parts = []
            reasoning_parts = []
            r_chunks = 0
            c_chunks = 0
            empty_chunks = 0
            r_chars = 0
            c_chars = 0
            finish_reason = None
            first_chunk_at = None
            first_reasoning_at = None
            first_content_at = None
            last_chunk_at = t_open
            last_hb = t_open

            for chunk in stream:
                now = time.perf_counter()
                last_chunk_at = now
                if first_chunk_at is None:
                    first_chunk_at = now

                if not chunk.choices:
                    empty_chunks += 1
                else:
                    choice = chunk.choices[0]
                    delta = choice.delta

                    r_text = getattr(delta, "reasoning_content", None)
                    if r_text:
                        r_chunks += 1
                        r_chars += len(r_text)
                        reasoning_parts.append(r_text)
                        if first_reasoning_at is None:
                            first_reasoning_at = now
                            print(f"[TTFR] {label} ttfr_s={now - t0:.3f}s")

                    if delta.content:
                        c_chunks += 1
                        c_chars += len(delta.content)
                        content_parts.append(delta.content)
                        if first_content_at is None:
                            first_content_at = now
                            print(f"[TTFT] {label} ttft_s={now - t0:.3f}s")

                    if choice.finish_reason:
                        finish_reason = choice.finish_reason
                        print(
                            f"[FINISH-CHUNK] {label} finish={finish_reason} "
                            f"elapsed={now - t0:.3f}s r={r_chunks} c={c_chunks}"
                        )

                if heartbeat_s > 0 and (now - last_hb) >= heartbeat_s:
                    print(
                        f"[HB] {label} elapsed={now - t0:.1f}s idle={now - last_chunk_at:.2f}s "
                        f"chunks=(r={r_chunks},c={c_chunks},empty={empty_chunks}) "
                        f"r_chars={r_chars} c_chars={c_chars}"
                    )
                    last_hb = now

            t_end = time.perf_counter()
            total_s = round(t_end - t0, 3)
            ttfr_s = round(first_reasoning_at - t0, 3) if first_reasoning_at else None
            ttft_s = round(first_content_at - t0, 3) if first_content_at else None
            content = "".join(content_parts).strip()
            parsed = parse_json_output(content)
            normalized = parsed.get("normalized_title") if isinstance(parsed, dict) else None
            json_valid = isinstance(normalized, str) and bool(normalized.strip())

            print(
                f"[PASS] {label} total={total_s:.3f}s open={open_s:.3f}s ttfr={ttfr_s}s "
                f"ttft={ttft_s}s finish={finish_reason} json={json_valid} "
                f"r_chars={r_chars} c_chars={c_chars} out={normalized!r}"
            )
            return {
                "wave": wave,
                "key": key,
                "model": model,
                "idx": idx,
                "pub_label": pub_label,
                "clean_title": clean_title,
                "normalized_title": normalized,
                "max_tokens": max_tokens,
                "reasoning_budget": reasoning_budget,
                "attempts": attempt,
                "status": "PASS",
                "status_code": 200,
                "sent_offset_s": first_sent_offset_s,
                "open_s": round(open_s, 3),
                "ttfr_s": ttfr_s,
                "ttft_s": ttft_s,
                "total_s": total_s,
                "finish_reason": finish_reason,
                "reasoning_chars": r_chars,
                "content_chars": c_chars,
                "json_valid": json_valid,
                "raw_content": content,
            }
        except Exception as exc:
            last_exc = exc
            attempt_s = round(time.perf_counter() - t0, 3)
            last_status_code = getattr(exc, "status_code", None) if isinstance(exc, APIStatusError) else None
            is_5xx = isinstance(exc, APIStatusError) and last_status_code in (500, 502, 503, 504)
            print(
                f"[ERR] {label} elapsed={attempt_s:.3f}s status={last_status_code} "
                f"retryable_5xx={is_5xx} err_type={type(exc).__name__} err={str(exc)[:220]}"
            )
            if is_5xx and attempt < max_attempts:
                backoff_s = 2.0 * attempt
                print(f"[RETRY-5XX] {label} sleeping {backoff_s:.1f}s before retry")
                time.sleep(backoff_s)
                continue
            break

    total_s = round(time.perf_counter() - t_first_send, 3)
    print(f"[FAIL] {base_label} wall={total_s:.3f}s status={last_status_code} err_type={type(last_exc).__name__}")
    return {
        "wave": wave,
        "key": key,
        "model": model,
        "idx": idx,
        "pub_label": pub_label,
        "clean_title": clean_title,
        "normalized_title": None,
        "max_tokens": max_tokens,
        "reasoning_budget": reasoning_budget,
        "attempts": max_attempts,
        "status": "FAIL",
        "status_code": last_status_code,
        "sent_offset_s": first_sent_offset_s,
        "total_s": total_s,
        "error_type": type(last_exc).__name__ if last_exc else "UnknownError",
        "error": str(last_exc),
    }


def summarize_group(rows: list[dict]) -> dict:
    passed = [r for r in rows if r["status"] == "PASS"]
    failed = [r for r in rows if r["status"] != "PASS"]
    totals = [r["total_s"] for r in passed]
    opens = [r["open_s"] for r in passed if r.get("open_s") is not None]
    ttfts = [r["ttft_s"] for r in passed if r.get("ttft_s") is not None]
    codes = {}
    for r in failed:
        k = str(r.get("status_code") or r.get("error_type") or "ERR")
        codes[k] = codes.get(k, 0) + 1
    return {
        "count": len(rows),
        "pass": len(passed),
        "fail": len(failed),
        "json_valid": sum(1 for r in passed if r.get("json_valid")),
        "retried_pass": sum(1 for r in passed if r.get("attempts", 1) > 1),
        "error_breakdown": codes,
        "open_min": round(min(opens), 3) if opens else None,
        "open_med": round(statistics.median(opens), 3) if opens else None,
        "open_max": round(max(opens), 3) if opens else None,
        "ttft_min": round(min(ttfts), 3) if ttfts else None,
        "ttft_med": round(statistics.median(ttfts), 3) if ttfts else None,
        "ttft_max": round(max(ttfts), 3) if ttfts else None,
        "total_min": round(min(totals), 3) if totals else None,
        "total_med": round(statistics.median(totals), 3) if totals else None,
        "total_p90": percentile(totals, 90),
        "total_max": round(max(totals), 3) if totals else None,
    }


def write_step_summary(
    results: list[dict],
    skipped_indices: set[int],
    stats_by_model: dict,
    stats_by_wave: dict,
    meta: dict,
    model_limits: dict,
) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return

    lines = [
        "## Nemotron English-Only Burst Normalization Summary (`movie_name` + `clean_title` only)",
        f"- **Movie:** `{MOVIE_NAME}`",
        f"- **Filter:** {meta['english_count']} English sent / {meta['skipped_non_english']} non-English skipped locally (total {meta['total_titles']})",
        f"- **VL limits:** `max_tokens={model_limits['vl']['max_tokens']}`, `reasoning_budget={model_limits['vl']['reasoning_budget']}`, `reasoning_effort=high`, `enable_thinking=True`",
        f"- **Ultra limits:** `max_tokens={model_limits['ultra']['max_tokens']}`, `reasoning_budget={model_limits['ultra']['reasoning_budget']}`, `reasoning_effort=high`, `enable_thinking=True`",
        f"- **Wave scheduling:** up to `{meta['burst_per_model']}` per model per wave, `{meta['wave_delay_s']}s` between triggers → **{len(meta['waves'])} wave(s)** executed",
        f"- **Total wall time:** **{meta['total_wall_s']}s**",
        "",
        "### Wave Triggers",
        "| Wave | Calls (Ultra + VL) | Trigger Timestamp | Gap From Prev Trigger (s) |",
        "| --- | --- | --- | --- |",
    ]
    for w in meta["waves"]:
        gap_txt = "—" if w["gap_from_prev_s"] is None else f"{w['gap_from_prev_s']}s"
        lines.append(
            f"| Wave {w['wave']} | {w['total_calls']} ({w['per_model']} + {w['per_model']}) | `{w['trigger_ts']}` | {gap_txt} |"
        )

    lines.extend([
        "",
        "### Latency & Status by Model",
        "| Model | Pass / Total | Valid JSON | 5xx Retried | Errors | Open min/med/max (s) | TTFT min/med/max (s) | Total min/med/p90/max (s) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ])
    for key in ["ultra", "vl"]:
        s = stats_by_model[key]
        errs = ", ".join(f"{k}:{v}" for k, v in s["error_breakdown"].items()) or "none"
        lines.append(
            f"| `{key}` | {s['pass']}/{s['count']} | {s['json_valid']}/{s['count']} | {s['retried_pass']} | {errs} | "
            f"{s['open_min']} / {s['open_med']} / {s['open_max']} | "
            f"{s['ttft_min']} / {s['ttft_med']} / {s['ttft_max']} | "
            f"{s['total_min']} / {s['total_med']} / {s['total_p90']} / {s['total_max']} |"
        )

    lines.extend([
        "",
        "### Latency & Status by Wave",
        "| Wave | Pass / Total | Errors | Total min/med/p90/max (s) |",
        "| --- | --- | --- | --- |",
    ])
    for w_num in sorted(stats_by_wave):
        s = stats_by_wave[w_num]
        errs = ", ".join(f"{k}:{v}" for k, v in s["error_breakdown"].items()) or "none"
        lines.append(
            f"| Wave {w_num} | {s['pass']}/{s['count']} | {errs} | "
            f"{s['total_min']} / {s['total_med']} / {s['total_p90']} / {s['total_max']} |"
        )

    by_model_idx = {(r["key"], r["idx"]): r for r in results}
    lines.extend([
        "",
        "### Normalized `clean_title` Output (All 22)",
        "| # | Original `clean_title` | Ultra (W/s) | Ultra Output | VL (W/s) | VL Output |",
        "| --- | --- | --- | --- | --- | --- |",
    ])
    for idx, (_pub_label, orig) in enumerate(CLEAN_TITLES):
        if idx in skipped_indices:
            lines.append(
                f"| {idx + 1} | {orig.replace('|', '/')} | SKIPPED | *(non-English — not sent)* | SKIPPED | *(non-English — not sent)* |"
            )
            continue
        u = by_model_idx.get(("ultra", idx), {})
        v = by_model_idx.get(("vl", idx), {})
        u_meta = (
            f"W{u.get('wave')}/{u.get('total_s')}s"
            if u.get("status") == "PASS"
            else f"W{u.get('wave')}/FAIL({u.get('status_code') or u.get('error_type')})"
        )
        v_meta = (
            f"W{v.get('wave')}/{v.get('total_s')}s"
            if v.get("status") == "PASS"
            else f"W{v.get('wave')}/FAIL({v.get('status_code') or v.get('error_type')})"
        )
        u_out = (u.get("normalized_title") or "—").replace("|", "/")
        v_out = (v.get("normalized_title") or "—").replace("|", "/")
        lines.append(f"| {idx + 1} | {orig.replace('|', '/')} | {u_meta} | {u_out} | {v_meta} | {v_out} |")

    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main() -> None:
    t_run = time.perf_counter()
    parser = argparse.ArgumentParser()
    parser.add_argument("--burst-per-model", type=int, default=20)
    parser.add_argument("--wave-delay-s", type=float, default=65.0)
    parser.add_argument("--vl-max-tokens", type=int, default=1000000)
    parser.add_argument("--vl-reasoning-budget", type=int, default=100000)
    parser.add_argument("--ultra-max-tokens", type=int, default=1000000)
    parser.add_argument("--ultra-reasoning-budget", type=int, default=30000)
    parser.add_argument("--timeout-s", type=float, default=180.0)
    parser.add_argument("--heartbeat-s", type=float, default=3.0)
    parser.add_argument("--retries-5xx", type=int, default=1)
    parser.add_argument("--strict-exit", action="store_true")
    args = parser.parse_args()

    burst_per_model = max(1, args.burst_per_model)
    model_limits = {
        "vl": {
            "max_tokens": args.vl_max_tokens,
            "reasoning_budget": args.vl_reasoning_budget,
        },
        "ultra": {
            "max_tokens": args.ultra_max_tokens,
            "reasoning_budget": args.ultra_reasoning_budget,
        },
    }

    for k, lim in model_limits.items():
        if lim["reasoning_budget"] != -1 and lim["reasoning_budget"] >= lim["max_tokens"]:
            print(
                f"[WARN] {k}: reasoning_budget ({lim['reasoning_budget']}) >= max_tokens ({lim['max_tokens']}); "
                "NIM requires reasoning_budget < max_tokens (or -1)."
            )

    print(f"[RUN-START] args={vars(args)}")

    # 1. Filter out Hindi / non-English script strings BEFORE scheduling
    english_items = []
    skipped_items = []
    for idx, (pub_label, clean_title) in enumerate(CLEAN_TITLES):
        if is_non_english_script(clean_title):
            skipped_items.append({"idx": idx, "pub_label": pub_label, "clean_title": clean_title})
            print(f"[SKIP-NON-EN] #{idx + 1:02d}:{pub_label} (not sent to LLM)")
        else:
            english_items.append({"idx": idx, "pub_label": pub_label, "clean_title": clean_title})

    skipped_indices = {s["idx"] for s in skipped_items}
    en_total = len(english_items)

    # 2. Chunk English items into waves of <= burst_per_model (20) per model
    wave_chunks = [
        english_items[i : i + burst_per_model]
        for i in range(0, en_total, burst_per_model)
    ]
    total_jobs = en_total * len(MODELS)

    print(
        f"[PLAN] total_titles={len(CLEAN_TITLES)} english={en_total} skipped_non_english={len(skipped_items)} "
        f"burst_per_model={burst_per_model} waves={len(wave_chunks)} total_api_calls={total_jobs} "
        f"wave_delay_s={args.wave_delay_s} limits={json.dumps(model_limits)}"
    )

    if total_jobs == 0:
        print("[RUN-END] No English items to process.")
        return

    client = get_client(timeout_s=args.timeout_s, pool_size=max(100, total_jobs + 16))

    all_futures = []
    wave_meta = []
    prev_trigger_t = None

    with ThreadPoolExecutor(max_workers=max(total_jobs, 44)) as pool:
        en_counter = 0
        for wave_num, chunk in enumerate(wave_chunks, start=1):
            # If > burst_per_model (wave 2+), wait strictly wave_delay_s (65s) from prior trigger
            if prev_trigger_t is not None:
                target_t = prev_trigger_t + args.wave_delay_s
                while True:
                    remaining = target_t - time.perf_counter()
                    if remaining <= 0:
                        break
                    step = min(10.0, remaining)
                    done_so_far = sum(1 for f in all_futures if f.done())
                    print(
                        f"[WAVE{wave_num}-WAIT] {remaining:.1f}s left until Wave {wave_num} trigger "
                        f"(completed_so_far={done_so_far}/{len(all_futures)})"
                    )
                    time.sleep(step)

            wave_jobs = []
            for item in chunk:
                en_counter += 1
                for key in ["ultra", "vl"]:
                    wave_jobs.append(
                        {
                            "wave": wave_num,
                            "key": key,
                            "model": MODELS[key],
                            "idx": item["idx"],
                            "en_pos": en_counter,
                            "en_total": en_total,
                            "pub_label": item["pub_label"],
                            "clean_title": item["clean_title"],
                        }
                    )

            barrier = threading.Barrier(len(wave_jobs) + 1)
            for job in wave_jobs:
                all_futures.append(
                    pool.submit(
                        run_job,
                        client,
                        job,
                        barrier,
                        t_run,
                        model_limits,
                        args.timeout_s,
                        args.heartbeat_s,
                        args.retries_5xx,
                    )
                )

            barrier.wait(timeout=20.0)
            t_trigger = time.perf_counter()
            trigger_ts = ts_now()
            gap_s = round(t_trigger - prev_trigger_t, 3) if prev_trigger_t is not None else None
            prev_trigger_t = t_trigger

            wave_meta.append(
                {
                    "wave": wave_num,
                    "per_model": len(chunk),
                    "total_calls": len(wave_jobs),
                    "trigger_ts": trigger_ts,
                    "gap_from_prev_s": gap_s,
                }
            )
            gap_msg = f" exact_gap={gap_s:.3f}s" if gap_s is not None else ""
            print(
                f"[WAVE{wave_num}-TRIGGER] fired {len(wave_jobs)} calls "
                f"({len(chunk)} ultra + {len(chunk)} vl) at t+{t_trigger - t_run:.3f}s{gap_msg}"
            )

        results = [fut.result() for fut in as_completed(all_futures)]

    results.sort(key=lambda r: (r["wave"], r["key"], r["idx"]))
    total_wall_s = round(time.perf_counter() - t_run, 3)

    stats_by_model = {
        k: summarize_group([r for r in results if r["key"] == k]) for k in ["ultra", "vl"]
    }
    wave_nums = sorted({r["wave"] for r in results})
    stats_by_wave = {
        w: summarize_group([r for r in results if r["wave"] == w]) for w in wave_nums
    }

    meta = {
        "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_wall_s": total_wall_s,
        "total_titles": len(CLEAN_TITLES),
        "english_count": en_total,
        "skipped_non_english": len(skipped_items),
        "burst_per_model": burst_per_model,
        "wave_delay_s": args.wave_delay_s,
        "waves": wave_meta,
    }

    print(f"[STATS-MODEL] {json.dumps(stats_by_model)}")
    print(f"[STATS-WAVE]  {json.dumps(stats_by_wave)}")

    os.makedirs("logs", exist_ok=True)
    report_path = os.path.join("logs", "test_nvidia_burst_report.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "meta": meta,
                "args": vars(args),
                "model_limits": model_limits,
                "skipped_non_english": skipped_items,
                "stats_by_model": stats_by_model,
                "stats_by_wave": stats_by_wave,
                "results": results,
            },
            f,
            indent=2,
            ensure_ascii=False,
        )

    write_step_summary(results, skipped_indices, stats_by_model, stats_by_wave, meta, model_limits)
    print(f"[RUN-END] total_wall={total_wall_s}s report={report_path}")

    any_fail = any(r["status"] != "PASS" for r in results)
    if args.strict_exit and any_fail:
        sys.exit(1)


if __name__ == "__main__":
    main()
