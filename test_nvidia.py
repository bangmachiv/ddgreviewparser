#!/usr/bin/env python3
"""
Parallel 40 RPM NVIDIA NIM clean-titles normalization test:
  - vl:    nvidia/nemotron-3.5-super-vl-120b-a12b (reasoning_effort="high", enable_thinking=True)
  - ultra: nvidia/nemotron-3-ultra-550b-a55b      (reasoning_effort="high", enable_thinking=True)
  - Default max_tokens=1000000 (10L), stream=True, extreme IST|UTC logs, explicit 5xx retries.
"""

import argparse
import builtins
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from openai import APIStatusError, OpenAI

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
        {
            "Name": "Amar Ujala",
            "Review": "राघव जुयाल की कॉमेडी ने दिया सिरदर्द, दो घंटे तक दर्शकों के धैर्य की हुई परीक्षा",
            "Highlighted_Review": "राघव जुयाल की कॉमेडी ने दिया *सिरदर्द*, दो घंटे तक दर्शकों के धैर्य की हुई परीक्षा",
        },
        {
            "Name": "Bollywood Hungama",
            "Review": "BHAI TERA STAR HAI is a chaotic and unfunny comedy",
            "Highlighted_Review": "BHAI TERA STAR HAI is a chaotic and *unfunny* comedy",
        },
        {
            "Name": "Cinema Express",
            "Review": "Too wacky for its own good",
            "Highlighted_Review": "*Too wacky* for its own good",
        },
        {
            "Name": "Dainik Bhaskar",
            "Review": "कहानी में दम नहीं, कॉमेडी में हंसी नहीं, राघव जुयाल की पहली सोलो लीड ने किया सिरदर्द",
            "Highlighted_Review": "कहानी में दम नहीं, कॉमेडी में हंसी नहीं, राघव जुयाल की पहली सोलो लीड ने किया *सिरदर्द*",
        },
        {
            "Name": "Dainik Jagran",
            "Review": "कॉमेडी के नाम पर फूहड़ता, बेकार कहानी... राघव जुयाल से नहीं थी ऐसी उम्मीद!",
            "Highlighted_Review": "कॉमेडी के नाम पर *फूहड़ता*, बेकार कहानी... राघव जुयाल से नहीं थी ऐसी उम्मीद!",
        },
        {
            "Name": "Filmfare",
            "Review": "A Bumbling Comedy of Errors",
            "Highlighted_Review": "A *Bumbling* Comedy of Errors",
        },
        {
            "Name": "Free Press Journal",
            "Review": "Did Raghav Juyal’s Big Leap Into Solo Superstardom Just Turn Into Superstar-Doom?",
            "Highlighted_Review": "Did Raghav Juyal’s Big Leap Into Solo Superstardom Just Turn Into *Superstar-Doom*?",
        },
        {
            "Name": "Hindustan Times",
            "Review": "This Raghav Juyal-Sanjay Kapoor comedy film leaves you asking... 'Why?'",
            "Highlighted_Review": "This Raghav Juyal-Sanjay Kapoor comedy film leaves you asking... '*Why?*'",
        },
        {
            "Name": "India Today",
            "Review": "The only star was Vijay Deverakonda in Vijay Sales ad",
            "Highlighted_Review": "The only star was Vijay Deverakonda in *Vijay Sales ad*",
        },
        {
            "Name": "Koimoi",
            "Review": "Raghav Juyal's Film Is Unfunny, Aimless & Pointless!",
            "Highlighted_Review": "Raghav Juyal's Film Is *Unfunny*, Aimless & Pointless!",
        },
        {
            "Name": "Mid-Day",
            "Review": "Raghav Juyal’s comic timing can’t save this film",
            "Highlighted_Review": "Raghav Juyal’s comic timing *can’t save* this film",
        },
        {
            "Name": "Moneycontrol",
            "Review": "Raghav Juyal leads a comedy where the jokes need their own rescue mission",
            "Highlighted_Review": "Raghav Juyal leads a comedy where the jokes need their own *rescue mission*",
        },
        {
            "Name": "Movie Talkies",
            "Review": "A painful blow to filmmaking standards",
            "Highlighted_Review": "A *painful blow* to filmmaking standards",
        },
        {
            "Name": "Navbharat Times",
            "Review": "लाउड कॉमेडी और लचर स्‍क्रीनप्‍ले, 'स्टार' नहीं बन पाए राघव जुयाल",
            "Highlighted_Review": "लाउड कॉमेडी और *लचर स्‍क्रीनप्‍ले*, 'स्टार' नहीं बन पाए राघव जुयाल",
        },
        {
            "Name": "NDTV",
            "Review": "Raghav Juyal Shines, But The Comedy Falls Flat",
            "Highlighted_Review": "Raghav Juyal Shines, But The Comedy *Falls Flat*",
        },
        {
            "Name": "News18 Showsha",
            "Review": "Raghav Juyal Is On Fire But This Slapstick Comedy Runs Out of Steam Too Soon",
            "Highlighted_Review": "Raghav Juyal Is *On Fire* But This Slapstick Comedy Runs Out of Steam Too Soon",
        },
        {
            "Name": "Rediff.com",
            "Review": "Raghav Juyal's Film Is Absurd",
            "Highlighted_Review": "Raghav Juyal's Film Is *Absurd*",
        },
        {
            "Name": "Scroll.in",
            "Review": "Pointless comedy strains patience levels",
            "Highlighted_Review": "*Pointless comedy* strains patience levels",
        },
        {
            "Name": "The Federal",
            "Review": "Raghav Juyal's comedy promises a lot, delivers little",
            "Highlighted_Review": "Raghav Juyal's comedy promises a lot, *delivers little*",
        },
        {
            "Name": "The Indian Express",
            "Review": "Raghav Juyal film is a comedy with scant laughs",
            "Highlighted_Review": "Raghav Juyal film is a comedy with *scant laughs*",
        },
        {
            "Name": "The Times of India",
            "Review": "A nightmare of a comedy that drags on",
            "Highlighted_Review": "A *nightmare* of a comedy that drags on",
        },
        {
            "Name": "The Tribune",
            "Review": "More madness than amusement",
            "Highlighted_Review": "*More madness* than amusement",
        },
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
    """Thread-safe RPM limiter (default 40 RPM => 1.5s min spacing between request starts)."""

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
    print(f"[INIT] base_url={NIM_BASE_URL} key={masked} timeout_s={timeout_s} sdk_max_retries=0")
    return OpenAI(base_url=NIM_BASE_URL, api_key=key, timeout=timeout_s, max_retries=0)


def build_prompt() -> str:
    items = [
        {
            "i": idx,
            "Name": p["Name"],
            "Review": p["Review"],
            "Highlighted_Review": p["Highlighted_Review"],
        }
        for idx, p in enumerate(SAMPLE_PAYLOAD["publishers"])
    ]
    return (
        "Normalize the English movie review headlines into clean sentence case.\n"
        "Rules:\n"
        "1. Capitalize only the first word and proper nouns (people, movie titles, brands, places).\n"
        "2. Fix ALL-CAPS movie names (e.g., 'BHAI TERA STAR HAI' -> 'Bhai Tera Star Hai') and Title Case headlines.\n"
        "3. Preserve exact *...* highlight markers in Highlighted_Review so they match the normalized Review.\n"
        "4. Leave non-English (Hindi) Review and Highlighted_Review completely unchanged.\n"
        "5. Do not rewrite, shorten, or translate wording—only normalize casing and clean punctuation if needed.\n"
        "6. Return ONLY valid JSON with schema: {\"items\": [{\"i\": 0, \"Name\": \"...\", \"Review\": \"...\", \"Highlighted_Review\": \"...\"}]}.\n\n"
        + json.dumps({"movie_name": SAMPLE_PAYLOAD["movie_name"], "items": items}, ensure_ascii=False)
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
        return json.loads(text)
    except Exception:
        return None


def stream_once(
    client: OpenAI,
    limiter: RpmLimiter,
    payload: dict,
    label: str,
    timeout_s: float,
    heartbeat_s: float,
) -> dict:
    limiter.acquire(label)
    print(f"[REQ-SEND] {label} model={payload['model']} max_tokens={payload['max_tokens']} reasoning_effort={payload['reasoning_effort']}")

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
    first_reasoning_at = None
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
                if first_reasoning_at is None:
                    first_reasoning_at = now
                    print(f"[TTFR] {label} ttfr_s={now - t0:.3f}s")

            if delta.content:
                c_chunks += 1
                content_parts.append(delta.content)
                if first_content_at is None:
                    first_content_at = now
                    print(f"[TTFT] {label} ttft_s={now - t0:.3f}s")

            if choice.finish_reason:
                finish_reason = choice.finish_reason
                print(
                    f"[FINISH-CHUNK] {label} finish_reason={finish_reason} "
                    f"elapsed={now - t0:.3f}s r_chunks={r_chunks} c_chunks={c_chunks}"
                )

        if now - last_hb >= heartbeat_s:
            print(
                f"[HEARTBEAT] {label} elapsed={now - t0:.2f}s idle={now - last_chunk_at:.2f}s "
                f"chunks=(r={r_chunks},c={c_chunks},empty={empty_chunks}) "
                f"r_chars={sum(len(x) for x in reasoning_parts)} c_chars={sum(len(x) for x in content_parts)}"
            )
            last_hb = now

    t_end = time.perf_counter()
    content = "".join(content_parts).strip()
    reasoning = "".join(reasoning_parts).strip()
    parsed = parse_json_output(content)

    return {
        "total_s": round(t_end - t0, 3),
        "open_s": round(t_open - t0, 3),
        "ttfc_s": round(first_chunk_at - t0, 3) if first_chunk_at else None,
        "ttfr_s": round(first_reasoning_at - t0, 3) if first_reasoning_at else None,
        "ttft_s": round(first_content_at - t0, 3) if first_content_at else None,
        "reasoning_chunks": r_chunks,
        "content_chunks": c_chunks,
        "empty_chunks": empty_chunks,
        "reasoning_chars": len(reasoning),
        "content_chars": len(content),
        "finish_reason": finish_reason,
        "json_valid": parsed is not None and isinstance(parsed.get("items"), list),
        "item_count": len(parsed.get("items", [])) if isinstance(parsed, dict) else 0,
        "parsed": parsed,
        "raw_content": content,
    }


def run_model_with_retries(
    client: OpenAI,
    limiter: RpmLimiter,
    key: str,
    model: str,
    prompt: str,
    max_tokens: int,
    timeout_s: float,
    heartbeat_s: float,
    retries: int,
) -> dict:
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "stream": True,
        "reasoning_effort": "high",
        "extra_body": {"chat_template_kwargs": {"enable_thinking": True}},
    }

    t_wall = time.perf_counter()
    last_exc = None

    for attempt in range(1, retries + 2):
        label = f"norm:{key}:try{attempt}/{retries + 1}"
        try:
            metrics = stream_once(client, limiter, payload, label, timeout_s, heartbeat_s)
            wall_s = round(time.perf_counter() - t_wall, 3)
            print(
                f"[PASS] {label} wall={wall_s}s finish={metrics['finish_reason']} "
                f"json_valid={metrics['json_valid']} items={metrics['item_count']}/{len(SAMPLE_PAYLOAD['publishers'])} "
                f"r_chars={metrics['reasoning_chars']} c_chars={metrics['content_chars']}"
            )
            print(f"[OUTPUT-{key.upper()}]\n{metrics['raw_content']}")
            return {
                "key": key,
                "model": model,
                "max_tokens": max_tokens,
                "attempts": attempt,
                "status": "PASS",
                "wall_s": wall_s,
                **metrics,
            }
        except Exception as exc:
            last_exc = exc
            status_code = getattr(exc, "status_code", None)
            retryable = isinstance(exc, APIStatusError) and status_code in (429, 500, 502, 503, 504)
            print(
                f"[ERR] {label} err_type={type(exc).__name__} status={status_code} "
                f"retryable={retryable} err={exc}"
            )
            if retryable and attempt <= retries:
                backoff_s = 2.0 * attempt
                print(f"[RETRY-WAIT] {label} sleeping {backoff_s:.1f}s before retry")
                time.sleep(backoff_s)
                continue
            break

    wall_s = round(time.perf_counter() - t_wall, 3)
    return {
        "key": key,
        "model": model,
        "max_tokens": max_tokens,
        "attempts": retries + 1,
        "status": "FAIL",
        "wall_s": wall_s,
        "error_type": type(last_exc).__name__ if last_exc else "UnknownError",
        "error": str(last_exc),
    }


def write_step_summary(results: list[dict], total_wall_s: float) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return

    lines = [
        "## Nemotron Clean-Titles Normalization Summary",
        f"- Total wall time: **{total_wall_s}s**",
        "",
        "### Model Telemetry",
        "| Model | Status | Attempts | Open (s) | TTFR (s) | TTFT (s) | Total (s) | Reasoning Chars | Items | Finish | Error |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    by_key = {}
    for r in results:
        by_key[r["key"]] = r
        err = (r.get("error") or "").replace("|", "/").replace("\n", " ")[:80]
        lines.append(
            f"| `{r['key']}` | {r['status']} | {r.get('attempts')} | {r.get('open_s')} | "
            f"{r.get('ttfr_s')} | {r.get('ttft_s')} | {r.get('total_s')} | "
            f"{r.get('reasoning_chars')} | {r.get('item_count', 0)}/{len(SAMPLE_PAYLOAD['publishers'])} | "
            f"{r.get('finish_reason')} | {err} |"
        )

    def _map_items(res: dict | None) -> dict[int, dict]:
        if not res or not isinstance(res.get("parsed"), dict):
            return {}
        out = {}
        for item in res["parsed"].get("items", []):
            if isinstance(item, dict) and "i" in item:
                out[item["i"]] = item
        return out

    vl_map = _map_items(by_key.get("vl"))
    ultra_map = _map_items(by_key.get("ultra"))

    lines.extend([
        "",
        "### Normalized `Highlighted_Review` Comparison",
        "| # | Publisher | Original | VL (`high`) | Ultra (`high`) |",
        "| --- | --- | --- | --- | --- |",
    ])
    for idx, pub in enumerate(SAMPLE_PAYLOAD["publishers"]):
        orig = pub["Highlighted_Review"].replace("|", "/")
        vl_txt = (vl_map.get(idx, {}).get("Highlighted_Review") or "—").replace("|", "/")
        ul_txt = (ultra_map.get(idx, {}).get("Highlighted_Review") or "—").replace("|", "/")
        lines.append(f"| {idx + 1} | {pub['Name']} | {orig} | {vl_txt} | {ul_txt} |")

    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main() -> None:
    t_run = time.perf_counter()
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-tokens", type=int, default=1000000)
    parser.add_argument("--rpm-limit", type=float, default=40.0)
    parser.add_argument("--max-workers", type=int, default=4)
    parser.add_argument("--timeout-s", type=float, default=180.0)
    parser.add_argument("--heartbeat-s", type=float, default=3.0)
    parser.add_argument("--retries", type=int, default=2)
    args = parser.parse_args()

    print(f"[RUN-START] args={vars(args)}")
    client = get_client(timeout_s=args.timeout_s)
    limiter = RpmLimiter(rpm=args.rpm_limit)
    prompt = build_prompt()

    results = []
    with ThreadPoolExecutor(max_workers=args.max_workers) as pool:
        futs = [
            pool.submit(
                run_model_with_retries,
                client,
                limiter,
                k,
                m,
                prompt,
                args.max_tokens,
                args.timeout_s,
                args.heartbeat_s,
                args.retries,
            )
            for k, m in MODELS.items()
        ]
        for fut in as_completed(futs):
            results.append(fut.result())

    order = {"vl": 0, "ultra": 1}
    results.sort(key=lambda r: order.get(r["key"], 99))

    total_wall_s = round(time.perf_counter() - t_run, 3)
    os.makedirs("logs", exist_ok=True)
    report_path = os.path.join("logs", "test_nvidia_cleantitles_report.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "finished_at_utc": datetime.now(timezone.utc).isoformat(),
                "total_wall_s": total_wall_s,
                "args": vars(args),
                "results": results,
            },
            f,
            indent=2,
            ensure_ascii=False,
        )

    write_step_summary(results, total_wall_s)
    print(f"[RUN-END] total_wall={total_wall_s}s report={report_path}")

    if any(r["status"] != "PASS" for r in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
