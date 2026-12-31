#!/usr/bin/env python3
"""
Parallel 40 RPM Nemotron title-normalization stress test:
  - vl: nvidia/nemotron-3.5-super-vl-120b-a12b (reasoning_effort="high", enable_thinking=True)
  - ultra: nvidia/nemotron-3-ultra-550b-a55b (reasoning_effort="high", enable_thinking=True)
  - Default max_tokens=1000000 (10L) to test NIM gateway acceptance under high reasoning.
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

SAMPLE_PAYLOAD = {
    "movie_name": "Bhai Tera Star Hai",
    "release_date": "2026-08-30",
    "publishers": [
        {"Name": "Amar Ujala", "Review": "राघव जुयाल की कॉमेडी ने दिया सिरदर्द, दो घंटे तक दर्शकों के धैर्य की हुई परीक्षा", "Highlighted_Review": "राघव जुयाल की कॉमेडी ने दिया *सिरदर्द*, दो घंटे तक दर्शकों के धैर्य की हुई परीक्षा"},
        {"Name": "Bollywood Hungama", "Review": "BHAI TERA STAR HAI is a chaotic and unfunny comedy", "Highlighted_Review": "BHAI TERA STAR HAI is a chaotic and *unfunny* comedy"},
        {"Name": "Cinema Express", "Review": "Too wacky for its own good", "Highlighted_Review": "*Too wacky* for its own good"},
        {"Name": "Dainik Bhaskar", "Review": "कहानी में दम नहीं, कॉमेडी में हंसी नहीं, राघव जुयाल की पहली सोलो लीड ने किया सिरदर्द", "Highlighted_Review": "कहानी में दम नहीं, कॉमेडी में हंसी नहीं, राघव जुयाल की पहली सोलो लीड ने किया *सिरदर्द*"},
        {"Name": "Dainik Jagran", "Review": "कॉमेडी के नाम पर फूहड़ता, बेकार कहानी... राघव जुयाल से नहीं थी ऐसी उम्मीद!", "Highlighted_Review": "कॉमेडी के नाम पर *फूहड़ता*, बेकार कहानी... राघव जुयाल से नहीं थी ऐसी उम्मीद!"},
        {"Name": "Filmfare", "Review": "A Bumbling Comedy of Errors", "Highlighted_Review": "A *Bumbling* Comedy of Errors"},
        {"Name": "Free Press Journal", "Review": "Did Raghav Juyal’s Big Leap Into Solo Superstardom Just Turn Into Superstar-Doom?", "Highlighted_Review": "Did Raghav Juyal’s Big Leap Into Solo Superstardom Just Turn Into *Superstar-Doom*?"},
        {"Name": "Hindustan Times", "Review": "This Raghav Juyal-Sanjay Kapoor comedy film leaves you asking... 'Why?'", "Highlighted_Review": "This Raghav Juyal-Sanjay Kapoor comedy film leaves you asking... '*Why?*'"},
        {"Name": "India Today", "Review": "The only star was Vijay Deverakonda in Vijay Sales ad", "Highlighted_Review": "The only star was Vijay Deverakonda in *Vijay Sales ad*"},
        {"Name": "Koimoi", "Review": "Raghav Juyal's Film Is Unfunny, Aimless & Pointless!", "Highlighted_Review": "Raghav Juyal's Film Is *Unfunny*, Aimless & Pointless!"},
        {"Name": "Mid-Day", "Review": "Raghav Juyal’s comic timing can’t save this film", "Highlighted_Review": "Raghav Juyal’s comic timing *can’t save* this film"},
        {"Name": "Moneycontrol", "Review": "Raghav Juyal leads a comedy where the jokes need their own rescue mission", "Highlighted_Review": "Raghav Juyal leads a comedy where the jokes need their own *rescue mission*"},
        {"Name": "Movie Talkies", "Review": "A painful blow to filmmaking standards", "Highlighted_Review": "A *painful blow* to filmmaking standards"},
        {"Name": "Navbharat Times", "Review": "लाउड कॉमेडी और लचर स्‍क्रीनप्‍ले, 'स्टार' नहीं बन पाए राघव जुयाल", "Highlighted_Review": "लाउड कॉमेडी और *लचर स्‍क्रीनप्‍ले*, 'स्टार' नहीं बन पाए राघव जुयाल"},
        {"Name": "NDTV", "Review": "Raghav Juyal Shines, But The Comedy Falls Flat", "Highlighted_Review": "Raghav Juyal Shines, But The Comedy *Falls Flat*"},
        {"Name": "News18 Showsha", "Review": "Raghav Juyal Is On Fire But This Slapstick Comedy Runs Out of Steam Too Soon", "Highlighted_Review": "Raghav Juyal Is *On Fire* But This Slapstick Comedy Runs Out of Steam Too Soon"},
        {"Name": "Rediff.com", "Review": "Raghav Juyal's Film Is Absurd", "Highlighted_Review": "Raghav Juyal's Film Is *Absurd*"},
        {"Name": "Scroll.in", "Review": "Pointless comedy strains patience levels", "Highlighted_Review": "*Pointless comedy* strains patience levels"},
        {"Name": "The Federal", "Review": "Raghav Juyal's comedy promises a lot, delivers little", "Highlighted_Review": "Raghav Juyal's comedy promises a lot, *delivers little*"},
        {"Name": "The Indian Express", "Review": "Raghav Juyal film is a comedy with scant laughs", "Highlighted_Review": "Raghav Juyal film is a comedy with *scant laughs*"},
        {"Name": "The Times of India", "Review": "A nightmare of a comedy that drags on", "Highlighted_Review": "A *nightmare* of a comedy that drags on"},
        {"Name": "The Tribune", "Review": "More madness than amusement", "Highlighted_Review": "*More madness* than amusement"},
    ],
}


def ts_now() -> str:
    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(IST)
    return f"{now_ist.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]} IST | {now_utc.strftime('%H:%M:%S.%f')[:-3]}Z"


def print(*args, **kwargs):
    kwargs["flush"] = True
    with LOG_LOCK:
        builtins.print(f"[{ts_now()}]", *args, **kwargs)


class RpmLimiter:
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
    return OpenAI(base_url=NIM_BASE_URL, api_key=key, timeout=timeout_s, max_retries=0)


def build_prompt() -> str:
    titles = [
        {"i": idx, "Name": p["Name"], "Review": p["Review"], "Highlighted_Review": p["Highlighted_Review"]}
        for idx, p in enumerate(SAMPLE_PAYLOAD["publishers"])
    ]
    return (
        "Normalize English movie review titles into proper sentence case while keeping proper nouns "
        "(people, films, brands) capitalized and preserving *...* highlight markers. Leave non-English "
        "(e.g., Hindi) text unchanged. Return JSON only.\n\n"
        + json.dumps({"movie_name": SAMPLE_PAYLOAD["movie_name"], "items": titles}, ensure_ascii=False)
    )


def run_one(client: OpenAI, limiter: RpmLimiter, key: str, model: str, max_tokens: int, timeout_s: float, heartbeat_s: float) -> dict:
    label = f"norm:{key}:high:maxtok={max_tokens}"
    limiter.acquire(label)

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": build_prompt()}],
        "max_tokens": max_tokens,
        "stream": True,
        "reasoning_effort": "high",
        "extra_body": {"chat_template_kwargs": {"enable_thinking": True}},
    }
    print(f"[REQ-SEND] {label} model={model} max_tokens={max_tokens}")

    t0 = time.perf_counter()
    scoped = client.with_options(timeout=timeout_s)
    stream = scoped.chat.completions.create(**payload)
    t_open = time.perf_counter()
    print(f"[REQ-OPEN] {label} open_s={t_open - t0:.3f}s")

    content_parts = []
    r_chunks = 0
    c_chunks = 0
    finish_reason = None
    first_chunk_at = None
    last_hb = t_open

    for chunk in stream:
        now = time.perf_counter()
        if first_chunk_at is None:
            first_chunk_at = now
            print(f"[TTFC] {label} ttfc_s={now - t0:.3f}s")
        if chunk.choices:
            choice = chunk.choices[0]
            delta = choice.delta
            if getattr(delta, "reasoning_content", None):
                r_chunks += 1
            if delta.content:
                c_chunks += 1
                content_parts.append(delta.content)
            if choice.finish_reason:
                finish_reason = choice.finish_reason
        if now - last_hb >= heartbeat_s:
            print(f"[HEARTBEAT] {label} elapsed={now - t0:.2f}s r_chunks={r_chunks} c_chunks={c_chunks}")
            last_hb = now

    content = "".join(content_parts).strip()
    dt = time.perf_counter() - t0
    print(f"[DONE] {label} wall={dt:.3f}s finish={finish_reason} r_chunks={r_chunks} c_chunks={c_chunks} chars={len(content)}")
    return {
        "key": key,
        "model": model,
        "max_tokens": max_tokens,
        "status": "PASS",
        "wall_s": round(dt, 3),
        "ttfc_s": round(first_chunk_at - t0, 3) if first_chunk_at else None,
        "finish_reason": finish_reason,
        "reasoning_chunks": r_chunks,
        "content_chunks": c_chunks,
        "content": content,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-tokens", type=int, default=1000000)
    parser.add_argument("--rpm-limit", type=float, default=40.0)
    parser.add_argument("--max-workers", type=int, default=4)
    parser.add_argument("--timeout-s", type=float, default=120.0)
    parser.add_argument("--heartbeat-s", type=float, default=3.0)
    args = parser.parse_args()

    client = get_client(timeout_s=args.timeout_s)
    limiter = RpmLimiter(rpm=args.rpm_limit)

    results = []
    any_fail = False
    with ThreadPoolExecutor(max_workers=args.max_workers) as pool:
        futs = [
            pool.submit(run_one, client, limiter, k, m, args.max_tokens, args.timeout_s, args.heartbeat_s)
            for k, m in MODELS.items()
        ]
        for fut in as_completed(futs):
            try:
                results.append(fut.result())
            except Exception as exc:
                any_fail = True
                print(f"[FAIL] err_type={type(exc).__name__} err={exc}")
                results.append({"status": "FAIL", "error": str(exc)})

    os.makedirs("logs", exist_ok=True)
    out_path = os.path.join("logs", "test_nvidia_cleantitles_report.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    print(f"[SAVED] {out_path}")

    if any_fail:
        sys.exit(1)


if __name__ == "__main__":
    main()
