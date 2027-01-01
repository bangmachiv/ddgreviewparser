#!/usr/bin/env python3
"""
Queue-driven, movie-by-movie NVIDIA NIM title normalizer with rolling 40-RPM blockade:
  - Sends ONLY two variables to the LLM: movie_name and clean_title
  - Skips non-English (Hindi/Indic/Arabic) titles locally before queuing
  - Maintains a persistent rolling counter & timer (max 40 requests per 65s window)
  - Resolves ALL publishers for 1 movie completely before starting the next movie
  - Strict post-response sanity gate: ONLY letter casing may change; non-letters,
    digits, quotes, punctuation, spacing, and length must be byte-for-byte identical
  - Retry ladder per publisher on ANY failure (HTTP, timeout, loop, JSON, sanity):
      VL -> Ultra -> VL
  - Pushes failed publishers back into hitqueue immediately upon failure
  - Drains hitqueue up to 40 active calls until blockade pauses release
  - Defaults:
      * reasoning_effort="high", enable_thinking=True
      * VL:    max_tokens=1000000 (10L), reasoning_budget=100000 (1L)
      * Ultra: max_tokens=1000000 (10L), reasoning_budget=30000  (30k)
"""

import argparse
import builtins
import json
import os
import queue
import re
import statistics
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
from openai import APIStatusError, OpenAI

IST = ZoneInfo("Asia/Kolkata")
LOG_LOCK = threading.Lock()
NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"

MODELS = {
    "vl": "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "ultra": "nvidia/nemotron-3-ultra-550b-a55b",
}

RETRY_LADDER = ["vl", "ultra", "vl"]

SAMPLE_MOVIE = {
    "movie_name": "Bhai Tera Star Hai",
    "publishers": [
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
    ],
}

NON_ENGLISH_SCRIPT_RE = re.compile(
    r"[\u0900-\u097F\u0980-\u09FF\u0A00-\u0A7F\u0A80-\u0AFF"
    r"\u0B00-\u0B7F\u0B80-\u0BFF\u0C00-\u0C7F\u0C80-\u0CFF"
    r"\u0D00-\u0D7F\u0600-\u06FF]"
)


def is_non_english_script(text: str) -> bool:
    return bool(NON_ENGLISH_SCRIPT_RE.search(text or ""))


def verify_case_only_change(original: str, normalized: str | None) -> tuple[bool, str]:
    """
    Strict post-response sanity gate:
      - Exact same length (no added/dropped characters or whitespace shifts).
      - Non-letters (digits, spaces, punctuation, curly/straight quotes, symbols)
        must be byte-for-byte identical.
      - Letters may differ ONLY in case.
    """
    if not isinstance(normalized, str) or not normalized:
        return False, "empty_or_non_string"

    if len(original) != len(normalized):
        return False, f"length_mismatch(orig={len(original)}, norm={len(normalized)})"

    for i, (o, n) in enumerate(zip(original, normalized)):
        if o == n:
            continue
        if o.isalpha() and n.isalpha() and o.lower() == n.lower() and o.upper() == n.upper():
            continue
        return (
            False,
            f"illegal_char_change(idx={i}, orig={o!r} U+{ord(o):04X}, norm={n!r} U+{ord(n):04X})",
        )

    return True, "ok"


def ts_now() -> str:
    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(IST)
    return f"{now_ist.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]} IST | {now_utc.strftime('%H:%M:%S.%f')[:-3]}Z"


def print(*args, **kwargs):
    kwargs["flush"] = True
    with LOG_LOCK:
        builtins.print(f"[{ts_now()}]", *args, **kwargs)


class SlidingWindowGate:
    """
    Persistent rolling counter + timer enforcing at most `max_requests`
    dispatches in any `window_s` rolling span (e.g., 40 requests / 65s).
    Accessed solely by the single dispatcher loop.
    """

    def __init__(self, max_requests: int = 40, window_s: float = 65.0):
        self.max_requests = max(1, max_requests)
        self.window_s = float(window_s)
        self._sent_times: deque[float] = deque()
        self.total_dispatched = 0

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_s
        while self._sent_times and self._sent_times[0] <= cutoff:
            self._sent_times.popleft()

    def active_count(self) -> int:
        self._prune(time.monotonic())
        return len(self._sent_times)

    def seconds_until_open(self) -> float:
        now = time.monotonic()
        self._prune(now)
        if len(self._sent_times) < self.max_requests:
            return 0.0
        return max(0.05, self.window_s - (now - self._sent_times[0]))

    def try_acquire(self) -> tuple[bool, int, float]:
        """Returns (acquired, current_window_count, wait_s_if_blocked)."""
        now = time.monotonic()
        self._prune(now)
        if len(self._sent_times) < self.max_requests:
            self._sent_times.append(now)
            self.total_dispatched += 1
            return True, len(self._sent_times), 0.0
        wait_s = max(0.05, self.window_s - (now - self._sent_times[0]))
        return False, len(self._sent_times), wait_s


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
        "3. Do not rewrite, shorten, or change any punctuation, quotes, apostrophes, numbers, or spacing—only change letter casing.\n"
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


def execute_single_attempt(
    client: OpenAI,
    task: dict,
    model_key: str,
    model_limits: dict,
    timeout_s: float,
    heartbeat_s: float,
    loop_char_limit: int,
    t_run_start: float,
    completion_q: queue.Queue,
) -> None:
    attempt_num = task["attempt_idx"] + 1
    max_attempts = len(RETRY_LADDER)
    model_id = MODELS[model_key]
    max_tokens = model_limits[model_key]["max_tokens"]
    reasoning_budget = model_limits[model_key]["reasoning_budget"]
    label = (
        f"M{task['movie_idx'] + 1}:{model_key}[#{task['pub_idx'] + 1:02d} "
        f"try{attempt_num}/{max_attempts}]:{task['pub_label']}"
    )

    payload = {
        "model": model_id,
        "messages": [{"role": "user", "content": build_single_prompt(task["movie_name"], task["clean_title"])}],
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

    t0 = time.perf_counter()
    sent_offset_s = round(t0 - t_run_start, 3)
    stream = None
    attempt_record = {
        "attempt": attempt_num,
        "model_key": model_key,
        "model": model_id,
        "sent_offset_s": sent_offset_s,
        "status": "FAIL",
        "status_code": None,
        "fail_reason": None,
        "sanity_check": None,
        "open_s": None,
        "ttfr_s": None,
        "ttft_s": None,
        "total_s": None,
        "finish_reason": None,
        "reasoning_chars": 0,
        "content_chars": 0,
        "normalized_title": None,
    }

    try:
        scoped = client.with_options(timeout=timeout_s)
        stream = scoped.chat.completions.create(**payload)
        t_open = time.perf_counter()
        open_s = t_open - t0
        attempt_record["open_s"] = round(open_s, 3)
        print(f"[REQ-OPEN] {label} open_s={open_s:.3f}s")

        content_parts = []
        r_chunks = 0
        c_chunks = 0
        r_chars = 0
        c_chars = 0
        finish_reason = None
        first_reasoning_at = None
        first_content_at = None
        last_chunk_at = t_open
        last_hb = t_open

        for chunk in stream:
            now = time.perf_counter()
            elapsed = now - t0
            last_chunk_at = now

            if elapsed >= timeout_s:
                raise TimeoutError(f"Hard wall-clock timeout ({timeout_s:.1f}s) exceeded mid-stream")

            if chunk.choices:
                choice = chunk.choices[0]
                delta = choice.delta

                r_text = getattr(delta, "reasoning_content", None)
                if r_text:
                    r_chunks += 1
                    r_chars += len(r_text)
                    if first_reasoning_at is None:
                        first_reasoning_at = now
                        print(f"[TTFR] {label} ttfr_s={elapsed:.3f}s")

                if delta.content:
                    c_chunks += 1
                    c_chars += len(delta.content)
                    content_parts.append(delta.content)
                    if first_content_at is None:
                        first_content_at = now
                        print(f"[TTFT] {label} ttft_s={elapsed:.3f}s")

                if choice.finish_reason:
                    finish_reason = choice.finish_reason

            if loop_char_limit > 0 and c_chunks == 0 and r_chars >= loop_char_limit:
                raise RuntimeError(f"Thinking-loop cutoff triggered at r_chars={r_chars} with 0 content chunks")

            if heartbeat_s > 0 and (now - last_hb) >= heartbeat_s:
                print(
                    f"[HB] {label} elapsed={elapsed:.1f}s idle={now - last_chunk_at:.2f}s "
                    f"r={r_chunks}({r_chars}ch) c={c_chunks}({c_chars}ch)"
                )
                last_hb = now

        total_s = round(time.perf_counter() - t0, 3)
        content = "".join(content_parts).strip()
        parsed = parse_json_output(content)
        normalized = parsed.get("normalized_title") if isinstance(parsed, dict) else None

        attempt_record.update(
            {
                "status_code": 200,
                "ttfr_s": round(first_reasoning_at - t0, 3) if first_reasoning_at else None,
                "ttft_s": round(first_content_at - t0, 3) if first_content_at else None,
                "total_s": total_s,
                "finish_reason": finish_reason,
                "reasoning_chars": r_chars,
                "content_chars": c_chars,
                "normalized_title": normalized,
            }
        )

        # Strict verification gate ("failure of any kind")
        if finish_reason not in (None, "stop"):
            attempt_record["fail_reason"] = f"bad_finish_reason:{finish_reason}"
        elif not parsed or not isinstance(normalized, str) or not normalized:
            attempt_record["fail_reason"] = "invalid_json"
        else:
            sanity_ok, sanity_reason = verify_case_only_change(task["clean_title"], normalized)
            attempt_record["sanity_check"] = sanity_reason
            if not sanity_ok:
                attempt_record["fail_reason"] = f"sanity_failed:{sanity_reason}"
            else:
                attempt_record["status"] = "PASS"
                print(
                    f"[PASS] {label} total={total_s:.3f}s open={attempt_record['open_s']}s "
                    f"ttft={attempt_record['ttft_s']}s r_chars={r_chars} sanity=ok out={normalized!r}"
                )

        if attempt_record["status"] != "PASS":
            print(
                f"[FAIL-SANITY] {label} total={total_s:.3f}s reason={attempt_record['fail_reason']} "
                f"orig={task['clean_title']!r} got={normalized!r}"
            )

    except Exception as exc:
        total_s = round(time.perf_counter() - t0, 3)
        status_code = getattr(exc, "status_code", None) if isinstance(exc, APIStatusError) else None
        attempt_record.update(
            {
                "status": "FAIL",
                "status_code": status_code,
                "total_s": total_s,
                "fail_reason": f"{type(exc).__name__}(status={status_code}): {str(exc)[:180]}",
            }
        )
        print(
            f"[FAIL-ERR] {label} total={total_s:.3f}s status={status_code} "
            f"err={type(exc).__name__}: {str(exc)[:180]}"
        )
    finally:
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass
        completion_q.put((task, attempt_record))


def resolve_movie(
    movie_idx: int,
    movie: dict,
    client: OpenAI,
    pool: ThreadPoolExecutor,
    gate: SlidingWindowGate,
    model_limits: dict,
    timeout_s: float,
    heartbeat_s: float,
    loop_char_limit: int,
    t_run_start: float,
) -> dict:
    """
    Resolves ALL publishers for ONE movie using hitqueue + persistent 40-RPM gate.
    Returns only when every publisher of this movie is resolved (PASS, SKIPPED, or exhausted VL->Ultra->VL).
    """
    t_movie_start = time.perf_counter()
    movie_name = movie["movie_name"]
    publishers = movie["publishers"]

    hitqueue: deque[dict] = deque()
    completion_q: queue.Queue = queue.Queue()
    resolved_rows: dict[int, dict] = {}

    for pub_idx, (pub_label, clean_title) in enumerate(publishers):
        if is_non_english_script(clean_title):
            print(f"[SKIP-NON-EN] M{movie_idx + 1}[#{pub_idx + 1:02d}]:{pub_label} (not queued)")
            resolved_rows[pub_idx] = {
                "movie_idx": movie_idx,
                "movie_name": movie_name,
                "pub_idx": pub_idx,
                "pub_label": pub_label,
                "clean_title": clean_title,
                "final_title": clean_title,
                "status": "SKIPPED_NON_EN",
                "resolved_by": None,
                "attempts": [],
            }
        else:
            hitqueue.append(
                {
                    "movie_idx": movie_idx,
                    "movie_name": movie_name,
                    "pub_idx": pub_idx,
                    "pub_label": pub_label,
                    "clean_title": clean_title,
                    "attempt_idx": 0,  # starts at RETRY_LADDER[0] == "vl"
                    "attempts": [],
                }
            )

    en_total = len(hitqueue)
    unresolved = en_total
    in_flight = 0
    blockade_active = False
    last_blockade_log = 0.0

    print(
        f"[MOVIE-START] M{movie_idx + 1} '{movie_name}' total={len(publishers)} "
        f"english_queued={en_total} skipped={len(publishers) - en_total} "
        f"gate_active={gate.active_count()}/{gate.max_requests}"
    )

    while unresolved > 0:
        # 1. Drain hitqueue until empty OR 40-request blockade engages
        while hitqueue:
            acquired, active_cnt, wait_s = gate.try_acquire()
            if not acquired:
                now_m = time.monotonic()
                if (not blockade_active) or (now_m - last_blockade_log >= 15.0):
                    tag = "BLOCKADE" if not blockade_active else "BLOCKADE-WAIT"
                    print(
                        f"[{tag}] M{movie_idx + 1} counter={active_cnt}/{gate.max_requests} hit! "
                        f"Pausing hitqueue release (queued={len(hitqueue)}, in_flight={in_flight}, "
                        f"next_slot_in={wait_s:.2f}s)"
                    )
                    blockade_active = True
                    last_blockade_log = now_m
                break

            if blockade_active:
                print(
                    f"[BLOCKADE-LIFT] M{movie_idx + 1} slot opened (counter={active_cnt}/{gate.max_requests}); "
                    f"resuming hitqueue release"
                )
                blockade_active = False

            task = hitqueue.popleft()
            model_key = RETRY_LADDER[task["attempt_idx"]]
            in_flight += 1
            print(
                f"[GATE-SEND] M{movie_idx + 1}:{model_key}[#{task['pub_idx'] + 1:02d} "
                f"try{task['attempt_idx'] + 1}/{len(RETRY_LADDER)}]:{task['pub_label']} "
                f"counter={active_cnt}/{gate.max_requests} queued={len(hitqueue)} in_flight={in_flight}"
            )
            pool.submit(
                execute_single_attempt,
                client,
                task,
                model_key,
                model_limits,
                timeout_s,
                heartbeat_s,
                loop_char_limit,
                t_run_start,
                completion_q,
            )

        # 2. Wait for either a worker completion OR blockade slot opening (heartbeat every 15s while blocked)
        if hitqueue:
            wait_timeout = min(gate.seconds_until_open(), 15.0)
            if wait_timeout <= 0:
                continue
        else:
            wait_timeout = None

        completed_batch = []
        try:
            completed_batch.append(completion_q.get(timeout=wait_timeout))
        except queue.Empty:
            # Blockade timer expired (or 15s wait tick) -> re-check gate immediately
            continue

        # Drain any other already-finished completions non-blockingly
        while True:
            try:
                completed_batch.append(completion_q.get_nowait())
            except queue.Empty:
                break

        # 3. Process completions; on ANY failure immediately push back to hitqueue
        for task, rec in completed_batch:
            in_flight -= 1
            task["attempts"].append(rec)

            if rec["status"] == "PASS":
                resolved_rows[task["pub_idx"]] = {
                    "movie_idx": movie_idx,
                    "movie_name": movie_name,
                    "pub_idx": task["pub_idx"],
                    "pub_label": task["pub_label"],
                    "clean_title": task["clean_title"],
                    "final_title": rec["normalized_title"],
                    "status": "PASS",
                    "resolved_by": rec["model_key"],
                    "attempts": task["attempts"],
                }
                unresolved -= 1
            else:
                next_idx = task["attempt_idx"] + 1
                if next_idx < len(RETRY_LADDER):
                    task["attempt_idx"] = next_idx
                    next_model = RETRY_LADDER[next_idx]
                    hitqueue.append(task)
                    print(
                        f"[HITQUEUE-PUSH] M{movie_idx + 1}[#{task['pub_idx'] + 1:02d}]:{task['pub_label']} "
                        f"failed on {rec['model_key']} ({rec['fail_reason']}) -> queued for "
                        f"try{next_idx + 1}/{len(RETRY_LADDER)} ({next_model}) | "
                        f"queued={len(hitqueue)} gate={gate.active_count()}/{gate.max_requests}"
                    )
                else:
                    print(
                        f"[EXHAUSTED] M{movie_idx + 1}[#{task['pub_idx'] + 1:02d}]:{task['pub_label']} "
                        f"failed all {len(RETRY_LADDER)} attempts ({' -> '.join(RETRY_LADDER)}); keeping original"
                    )
                    resolved_rows[task["pub_idx"]] = {
                        "movie_idx": movie_idx,
                        "movie_name": movie_name,
                        "pub_idx": task["pub_idx"],
                        "pub_label": task["pub_label"],
                        "clean_title": task["clean_title"],
                        "final_title": task["clean_title"],
                        "status": "FAIL_EXHAUSTED",
                        "resolved_by": None,
                        "attempts": task["attempts"],
                    }
                    unresolved -= 1

    movie_wall_s = round(time.perf_counter() - t_movie_start, 3)
    ordered_rows = [resolved_rows[i] for i in range(len(publishers))]
    passed_cnt = sum(1 for r in ordered_rows if r["status"] == "PASS")
    failed_cnt = sum(1 for r in ordered_rows if r["status"] == "FAIL_EXHAUSTED")
    print(
        f"[MOVIE-DONE] M{movie_idx + 1} '{movie_name}' wall={movie_wall_s:.3f}s "
        f"pass={passed_cnt}/{en_total} fail_exhausted={failed_cnt} "
        f"gate_active={gate.active_count()}/{gate.max_requests} total_sent={gate.total_dispatched}"
    )
    return {
        "movie_idx": movie_idx,
        "movie_name": movie_name,
        "wall_s": movie_wall_s,
        "english_count": en_total,
        "passed": passed_cnt,
        "failed_exhausted": failed_cnt,
        "rows": ordered_rows,
    }


def write_step_summary(movie_reports: list[dict], meta: dict, model_limits: dict) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return

    all_attempts = [
        att
        for m in movie_reports
        for r in m["rows"]
        for att in r["attempts"]
    ]
    sanity_fails = sum(
        1 for a in all_attempts if (a.get("fail_reason") or "").startswith("sanity_failed:")
    )

    lines = [
        "## Nemotron Queue + 40-RPM Blockade Summary (`VL -> Ultra -> VL`)",
        f"- **Movies processed sequentially:** {len(movie_reports)}",
        f"- **Rate gate:** max `{meta['rpm_limit']}` requests per `{meta['window_s']}s` rolling window (total API calls sent: **{meta['total_api_calls']}**)",
        f"- **Strict sanity verifier:** case-only alpha changes allowed; non-alpha byte-identical (**{sanity_fails}** sanity failures caught)",
        f"- **VL limits:** `max_tokens={model_limits['vl']['max_tokens']}`, `reasoning_budget={model_limits['vl']['reasoning_budget']}`, `reasoning_effort=high`, `enable_thinking=True`",
        f"- **Ultra limits:** `max_tokens={model_limits['ultra']['max_tokens']}`, `reasoning_budget={model_limits['ultra']['reasoning_budget']}`, `reasoning_effort=high`, `enable_thinking=True`",
        f"- **Total wall time:** **{meta['total_wall_s']}s**",
        "",
        "### Per-Movie Resolution",
        "| Movie # | Movie Name | English Pass | Exhausted Fail | Wall Time (s) |",
        "| --- | --- | --- | --- | --- |",
    ]
    for m in movie_reports:
        lines.append(
            f"| M{m['movie_idx'] + 1} | {m['movie_name']} | {m['passed']}/{m['english_count']} | {m['failed_exhausted']} | {m['wall_s']} |"
        )

    lines.extend([
        "",
        "### API Attempt Stats by Model",
        "| Model | Attempts | Pass | Fail | Sanity Fails | Total min/med/p90/max (s) |",
        "| --- | --- | --- | --- | --- | --- |",
    ])
    for key in ["vl", "ultra"]:
        subset = [a for a in all_attempts if a["model_key"] == key]
        passed = [a for a in subset if a["status"] == "PASS"]
        s_fails = sum(1 for a in subset if (a.get("fail_reason") or "").startswith("sanity_failed:"))
        totals = [a["total_s"] for a in passed if a["total_s"] is not None]
        if totals:
            t_str = f"{round(min(totals), 3)} / {round(statistics.median(totals), 3)} / {percentile(totals, 90)} / {round(max(totals), 3)}"
        else:
            t_str = "— / — / — / —"
        lines.append(
            f"| `{key}` | {len(subset)} | {len(passed)} | {len(subset) - len(passed)} | {s_fails} | {t_str} |"
        )

    first_movie = movie_reports[0]
    lines.extend([
        "",
        f"### Normalized Outputs — M1: `{first_movie['movie_name']}`",
        "| # | Publisher | Status / Ladder | Final Title |",
        "| --- | --- | --- | --- |",
    ])
    for r in first_movie["rows"]:
        if r["status"] == "SKIPPED_NON_EN":
            ladder = "SKIPPED (non-English)"
        else:
            steps = " → ".join(
                f"{a['model_key']}({a['status']},{a['total_s']}s)"
                + (f"[{a['fail_reason'][:40]}]" if a["status"] != "PASS" and a.get("fail_reason") else "")
                for a in r["attempts"]
            )
            ladder = f"{r['status']}: {steps}"
        lines.append(
            f"| {r['pub_idx'] + 1} | {r['pub_label']} | {ladder.replace('|', '/')} | {r['final_title'].replace('|', '/')} |"
        )

    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main() -> None:
    t_run = time.perf_counter()
    parser = argparse.ArgumentParser()
    parser.add_argument("--rpm-limit", type=int, default=40)
    parser.add_argument("--window-s", type=float, default=65.0)
    parser.add_argument(
        "--repeat-movies",
        type=int,
        default=1,
        help="Repeat sample movie N times sequentially to test multi-movie 40-RPM blockade",
    )
    parser.add_argument("--vl-max-tokens", type=int, default=1000000)
    parser.add_argument("--vl-reasoning-budget", type=int, default=100000)
    parser.add_argument("--ultra-max-tokens", type=int, default=1000000)
    parser.add_argument("--ultra-reasoning-budget", type=int, default=30000)
    parser.add_argument("--timeout-s", type=float, default=60.0)
    parser.add_argument("--heartbeat-s", type=float, default=5.0)
    parser.add_argument("--loop-char-limit", type=int, default=15000)
    parser.add_argument("--strict-exit", action="store_true")
    args = parser.parse_args()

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

    movies = [
        {
            "movie_name": SAMPLE_MOVIE["movie_name"],
            "publishers": SAMPLE_MOVIE["publishers"],
        }
        for _ in range(max(1, args.repeat_movies))
    ]

    print(
        f"[RUN-START] movies={len(movies)} ladder={' -> '.join(RETRY_LADDER)} "
        f"rpm_limit={args.rpm_limit} window_s={args.window_s} timeout_s={args.timeout_s} "
        f"loop_char_limit={args.loop_char_limit} limits={json.dumps(model_limits)}"
    )

    gate = SlidingWindowGate(max_requests=args.rpm_limit, window_s=args.window_s)
    client = get_client(timeout_s=args.timeout_s, pool_size=max(64, args.rpm_limit + 16))

    movie_reports = []
    with ThreadPoolExecutor(max_workers=max(args.rpm_limit, 40)) as pool:
        for m_idx, movie in enumerate(movies):
            report = resolve_movie(
                movie_idx=m_idx,
                movie=movie,
                client=client,
                pool=pool,
                gate=gate,
                model_limits=model_limits,
                timeout_s=args.timeout_s,
                heartbeat_s=args.heartbeat_s,
                loop_char_limit=args.loop_char_limit,
                t_run_start=t_run,
            )
            movie_reports.append(report)

    total_wall_s = round(time.perf_counter() - t_run, 3)
    meta = {
        "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_wall_s": total_wall_s,
        "rpm_limit": args.rpm_limit,
        "window_s": args.window_s,
        "total_api_calls": gate.total_dispatched,
        "retry_ladder": RETRY_LADDER,
    }

    os.makedirs("logs", exist_ok=True)
    report_path = os.path.join("logs", "test_nvidia_queue_report.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "meta": meta,
                "args": vars(args),
                "model_limits": model_limits,
                "movies": movie_reports,
            },
            f,
            indent=2,
            ensure_ascii=False,
        )

    write_step_summary(movie_reports, meta, model_limits)
    print(f"[RUN-END] total_wall={total_wall_s}s total_api_calls={gate.total_dispatched} report={report_path}")

    any_exhausted = any(m["failed_exhausted"] > 0 for m in movie_reports)
    if args.strict_exit and any_exhausted:
        sys.exit(1)


if __name__ == "__main__":
    main()
