#!/usr/bin/env python3
"""
05-B_clean.py
Uses Google's Gemini API to clean raw article titles.
Enforces the Execution Gate: Processes eligible publishers with extracted article_title,
updates reviews_<slug>.json, logs to 05-B_clean.json, and updates ai_processing_logs.json.
"""

import builtins
import json
import os
import glob
import re
import time
import html
from datetime import datetime
from google import genai
from google.genai import errors

# ---------------------------------------------------------------------------
# Global Print Override for Real-Time CI/CD Streaming
# ---------------------------------------------------------------------------
def print(*args, **kwargs):
    kwargs['flush'] = True
    builtins.print(*args, **kwargs)

# ---------------------------------------------------------------------------
# Configuration & Absolute Pathing
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROMPT_FILE = os.path.join(BASE_DIR, "prompts", "prompt_clean_titles.txt")
REVIEWS_DIR = os.path.join(BASE_DIR, "data", "reviews")
LOGS_DIR = os.path.join(BASE_DIR, "logs")

HINDI_PUBLISHERS = {
    "amar-ujala",
    "dainik-bhaskar",
    "dainik-jagran",
    "navbharat-times"
}

REVIEW_PHRASES = sorted([
    "review", "movie review", "film review", "hindi review",
    "hindi movie review", "movie review and rating", "review and rating",
    "रिव्यू", "समीक्षा", "मूवी रिव्यू", "मूवी समीक्षा",
    "फिल्म रिव्यू", "फिल्म समीक्षा", "हिंदी रिव्यू"
], key=len, reverse=True)

ALPHANUM_RE = re.compile(r'[a-z0-9\u0900-\u097F]')

# ---------------------------------------------------------------------------
# Gemini API Setup
# ---------------------------------------------------------------------------
API_KEY = os.environ.get("GEMINI_API_KEY")
if not API_KEY:
    print("[ERROR] GEMINI_API_KEY environment variable not found!")
    exit(1)

client = genai.Client(api_key=API_KEY)

MODEL_CONFIG = [
    {"name": "gemini-3.5-flash-lite", "priority": 1, "enabled": True},
    {"name": "gemini-3.1-flash-lite", "priority": 2, "enabled": True}
]

# -----------------------------------------------------------------------------
# 7-Column Pipeline Metric Tracker
# -----------------------------------------------------------------------------
class PipelineTracker:
    def __init__(self, metric_name, earlier_completed, earlier_pending):
        self.metric_name = metric_name
        self.earlier_completed = earlier_completed
        self.earlier_pending = earlier_pending
        self.processed = 0
        self.succeeded = 0
        self.failed = 0

    def add_success(self, count=1):
        self.processed += count
        self.succeeded += count

    def add_failure(self, count=1):
        self.processed += count
        self.failed += count

    def print_summary(self):
        new_completed = self.earlier_completed + self.succeeded
        new_pending = self.earlier_pending - self.succeeded

        print("\n" + "=" * 125)
        print(f" PIPELINE METRIC: {self.metric_name}")
        print("=" * 125)
        print(f"| {'Earlier Completed':^17} | {'Earlier Pending':^15} | {'Processed':^9} | {'Success':^7} | {'Failure':^7} | {'New Completed':^13} | {'New Pending':^11} |")
        print("-" * 125)
        print(f"| {self.earlier_completed:^17} | {self.earlier_pending:^15} | {self.processed:^9} | {self.succeeded:^7} | {self.failed:^7} | {new_completed:^13} | {new_pending:^11} |")
        print("=" * 125 + "\n")

# ---------------------------------------------------------------------------
# Eligibility, Pre/Post-Cleaning & Validation Helpers
# ---------------------------------------------------------------------------
def is_publisher_eligible(pub):
    review_url = pub.get("review_url", "PENDING")
    download_status = pub.get("webpage_download", pub.get("webpage_extraction_successful", "PENDING"))
    classified_by = pub.get("classified_by", "PENDING")
    adjudication_status = pub.get("webpage_content_adjudication", "PENDING")

    if download_status != "SUCCESS" or review_url in ["PENDING", "NA", ""]:
        return False
    if classified_by != "AI":
        return True
    return adjudication_status == "YES"

def trim_outside_hindi_span(raw_title: str, pub_id: str) -> str:
    """
    Fix #1 (Pre-LLM): For Hindi publishers, keeps only the span from the first
    Devanagari character to the last Devanagari character, preserving immediately
    attached quotes or terminal punctuation.
    """
    if pub_id not in HINDI_PUBLISHERS or not raw_title:
        return raw_title

    match = re.search(r"['\"‘“]?[\u0900-\u097F].*[\u0900-\u097F]['\"’”!?।]*", raw_title)
    return match.group(0).strip() if match else raw_title

def compress_with_map(text: str):
    """Returns (compressed_str, original_index_map) preserving Devanagari matras."""
    chars, indices = [], []
    for idx, ch in enumerate(text):
        low = ch.lower()
        if ALPHANUM_RE.match(low):
            chars.append(low)
            indices.append(idx)
    return "".join(chars), indices

def post_clean_title(cleaned: str, search_titles: list) -> str:
    """
    Fix #2 & #3 (Post-LLM):
    - Issue #2: Strip unordered [movie + review_phrase] prefixes using 02-A style compression.
    - Issue #3: If no review keyword, strip [movie + any special char] prefix.
    - Trim leading special chars up to first alphanum/Devanagari char and capitalize Latin start.
    """
    if not cleaned:
        return cleaned

    text = cleaned.strip()
    comp_text, idx_map = compress_with_map(text)

    if comp_text and search_titles:
        prefixes = []
        for title in search_titles:
            cm, _ = compress_with_map(title)
            if not cm:
                continue
            for phrase in REVIEW_PHRASES:
                cp, _ = compress_with_map(phrase)
                prefixes.append(cm + cp)
                prefixes.append(cp + cm)
        prefixes.sort(key=len, reverse=True)

        # Issue #2: Strip unordered [movie + review_phrase] prefix
        matched = False
        for pref in prefixes:
            if comp_text.startswith(pref):
                cut_pos = idx_map[len(pref) - 1] + 1
                text = text[cut_pos:]
                matched = True
                break

        # Issue #3: Strip [movie + any special char] prefix
        if not matched:
            for title in sorted(search_titles, key=len, reverse=True):
                cm, _ = compress_with_map(title)
                if cm and comp_text.startswith(cm):
                    cut_pos = idx_map[len(cm) - 1] + 1
                    remainder = text[cut_pos:]
                    if re.match(r"^\s*[^a-zA-Z0-9\u0900-\u097F\s]", remainder):
                        text = remainder
                        break

    # Trim all leading special chars up to first alphanum/Devanagari char
    text = re.sub(r"^[^a-zA-Z0-9\u0900-\u097F]+", "", text)

    # Capitalize first character if Latin letter
    if text and text[0].isascii() and text[0].isalpha():
        text = text[0].upper() + text[1:]

    return text.strip()

def extract_words(text):
    """Fix #4: Devanagari-safe tokenization so matras (e.g. कॉमेडी vs कोमेडी) stay intact."""
    if not text:
        return []
    return re.findall(r'[a-z0-9\u0900-\u097F]+', text.lower())

def validate_cleaned_title(cleaned_title, original_title):
    if not cleaned_title or not cleaned_title.strip():
        return False
    clean_words = extract_words(cleaned_title)
    if not clean_words:
        return False
    original_words_set = set(extract_words(original_title))
    for word in clean_words:
        if word not in original_words_set:
            print(f"      [Validation Fail] Word '{word}' is not in the original title!")
            return False
    return True

# ---------------------------------------------------------------------------
# Core Gemini Cleaning Logic
# ---------------------------------------------------------------------------
def clean_title_with_gemini(movie_name, search_titles, pub_id, raw_title, models_config, prompt_template):
    active_models = sorted(
        [m for m in models_config if m.get("enabled", True)],
        key=lambda x: x.get("priority", 999)
    )

    # 1. Pre-LLM: HTML unescape + Hindi span trim
    unescaped_raw = html.unescape(raw_title)
    prepped_raw = trim_outside_hindi_span(unescaped_raw, pub_id)
    if prepped_raw != unescaped_raw:
        print(f"      [Pre-Trim Hindi] {prepped_raw}")

    prompt = prompt_template.format(movie_name=movie_name, raw_title=prepped_raw)

    for model_info in active_models:
        model_name = model_info["name"]
        print(f"      [Attempting Model: {model_name}]")

        try:
            # 2. LLM Call
            response = client.models.generate_content(
                model=model_name,
                contents=prompt
            )

            if response and response.text:
                cleaned = html.unescape(response.text.strip())
                if (cleaned.startswith('"') and cleaned.endswith('"')) or (cleaned.startswith("'") and cleaned.endswith("'")):
                    cleaned = cleaned[1:-1].strip()

                # 3. Post-LLM: Issue #2 & #3 deterministic cleanup
                cleaned = post_clean_title(cleaned, search_titles)

                # 4. Sanity Check (Devanagari-safe word containment)
                if validate_cleaned_title(cleaned, prepped_raw):
                    print(f"      [Success with {model_name}]")
                    return cleaned, model_name
                else:
                    print(f"      [Output Rejected] Output failed strict word containment check.")

        except errors.APIError as e:
            print(f"      [API Error on {model_name}]: {e}")
        except Exception as e:
            print(f"      [Unexpected Error on {model_name}]: {e}")

        print("      [Waiting 5 seconds before model fallback attempt...]")
        time.sleep(5)

    return None, None

# ---------------------------------------------------------------------------
# File Processing & Pipeline Integration
# ---------------------------------------------------------------------------
def get_live_movies_map():
    """Returns dict mapping slug -> search_titles list from movies-live-today.json."""
    movies_map = {}
    live_master_file = os.path.join(BASE_DIR, "data", "movies", "movies-live-today.json")

    if os.path.exists(live_master_file):
        with open(live_master_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            movie_list = data if isinstance(data, list) else data.get("movies", [])
            for movie in movie_list:
                if isinstance(movie, dict) and "slug" in movie:
                    slug = movie["slug"]
                    titles = movie.get("search_titles") or ([movie["name"]] if movie.get("name") else [])
                    movies_map[slug] = titles
    else:
        search_path = os.path.join(BASE_DIR, "data", "movies", "*.json")
        for file_path in glob.glob(search_path):
            with open(file_path, "r", encoding="utf-8") as f:
                try:
                    data = json.load(f)
                    slug = data.get("slug") or data.get("movie", {}).get("slug")
                    name = data.get("name") or data.get("movie", {}).get("name")
                    titles = data.get("search_titles") or ([name] if name else [])
                    if slug:
                        movies_map[slug] = titles
                except Exception:
                    pass
    return movies_map

def process_cleaning_for_movie(json_path, prompt_template, search_titles):
    print("\n" + "=" * 80)
    print(f" CLEANING TITLES FOR LIVE MOVIE FILE: {os.path.basename(json_path)}")
    print("=" * 80)

    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    movie_name = data.get("movie", {}).get("name")
    movie_slug = data.get("movie", {}).get("slug")
    publishers = data.get("publishers", [])

    if not search_titles and movie_name:
        search_titles = [movie_name]

    movie_logs_dir = os.path.join(LOGS_DIR, f"logs_{movie_slug}")
    script_log_path = os.path.join(movie_logs_dir, "05-B_clean.json")
    ai_logs_path = os.path.join(movie_logs_dir, "ai_processing_logs.json")
    os.makedirs(movie_logs_dir, exist_ok=True)

    # Load ai_processing_logs.json if present
    ai_logs_data = {}
    if os.path.exists(ai_logs_path) and os.path.getsize(ai_logs_path) > 0:
        try:
            with open(ai_logs_path, "r", encoding="utf-8") as af:
                ai_logs_data = json.load(af)
        except json.JSONDecodeError:
            pass

    # -------------------------------------------------------------------------
    # Pre-Scan Metrics Calculation
    # -------------------------------------------------------------------------
    earlier_completed = 0
    earlier_pending = 0

    for pub in publishers:
        if not is_publisher_eligible(pub):
            continue

        article_title = pub.get("article_title", "PENDING")
        clean_title = pub.get("clean_title", "PENDING")

        if article_title not in ["PENDING", "FAILED", None, ""]:
            if clean_title not in ["PENDING", "FAILED", None, ""]:
                earlier_completed += 1
            else:
                earlier_pending += 1

    tracker = PipelineTracker("Titles Cleaned (Gemini)", earlier_completed, earlier_pending)

    movie_log_entry = {
        "earlier_completed": earlier_completed,
        "earlier_pending": earlier_pending,
        "processed": 0,
        "success": 0,
        "failure": 0,
        "new_completed": 0,
        "new_pending": 0,
        "publisher_details": {}
    }

    # -------------------------------------------------------------------------
    # Execution Loop
    # -------------------------------------------------------------------------
    for index, pub in enumerate(publishers, start=1):
        if not is_publisher_eligible(pub):
            continue

        pub_id = pub.get("publisher_id", f"publisher_{index}")
        raw_title = pub.get("article_title", "PENDING")
        existing_clean_title = pub.get("clean_title", "PENDING")

        # 1. Skip if no raw title is available for cleaning
        if raw_title in ["PENDING", "FAILED", None, ""]:
            continue

        # 2. Skip if already successfully cleaned
        if existing_clean_title not in ["PENDING", "FAILED", None, ""]:
            print(f"  [{index}/{len(publishers)}] [SKIP] {pub_id} title already cleaned.")
            continue

        print(f"\n  [*] Processing [{pub_id}]...")
        print(f"      Raw Title: {raw_title}")

        movie_log_entry["processed"] += 1
        cleaned, used_model = clean_title_with_gemini(
            movie_name, search_titles, pub_id, raw_title, MODEL_CONFIG, prompt_template
        )

        if pub_id not in ai_logs_data or not isinstance(ai_logs_data[pub_id], dict):
            ai_logs_data[pub_id] = {}

        if cleaned:
            pub["clean_title"] = cleaned
            ai_logs_data[pub_id]["05-B_clean"] = used_model
            print(f"      [SUCCESS] Saved clean_title: {cleaned}")
            tracker.add_success()
            movie_log_entry["success"] += 1
            movie_log_entry["publisher_details"][pub_id] = {
                "status": "SUCCESS",
                "model": used_model,
                "clean_title": cleaned
            }
        else:
            pub["clean_title"] = "FAILED"
            ai_logs_data[pub_id]["05-B_clean"] = "FAILED"
            print(f"      [FAILED] Output invalid or null across all models.")
            tracker.add_failure()
            movie_log_entry["failure"] += 1
            movie_log_entry["publisher_details"][pub_id] = {
                "status": "FAILED",
                "reason": "Validation failed or API error"
            }

        # Save reviews JSON & AI processing logs incrementally
        try:
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
        except Exception as e:
            print(f"[ERROR] Could not save updated review file: {e}")

        try:
            with open(ai_logs_path, "w", encoding="utf-8") as af:
                json.dump(ai_logs_data, af, indent=4, ensure_ascii=False)
        except Exception as e:
            print(f"[ERROR] Could not save ai_processing_logs.json: {e}")

        # Be nice to the API limits
        print("      [Waiting 10 seconds before next API call...]")
        time.sleep(10)

    # Finalize log summary
    movie_log_entry["new_completed"] = earlier_completed + movie_log_entry["success"]
    movie_log_entry["new_pending"] = earlier_pending - movie_log_entry["success"]

    # Safely write to 05-B_clean.json
    script_log_data = {}
    if os.path.exists(script_log_path) and os.path.getsize(script_log_path) > 0:
        try:
            with open(script_log_path, "r", encoding="utf-8") as lf:
                script_log_data = json.load(lf)
        except json.JSONDecodeError:
            pass

    timestamp = datetime.now().astimezone().isoformat()
    script_log_data[timestamp] = movie_log_entry

    try:
        with open(script_log_path, "w", encoding="utf-8") as lf:
            json.dump(script_log_data, lf, ensure_ascii=False, indent=4)
    except Exception as e:
        print(f"[ERROR] Could not write to log file: {e}")

    tracker.print_summary()


def main():
    print("================================================================")
    print(" FORENSIC DEBUGGING LOG: PATHS & FILESYSTEM")
    print("================================================================")
    print(f"[*] Raw __file__ path : {__file__}")
    print(f"[*] Base Directory    : {BASE_DIR}")
    print(f"[*] Expected Prompt   : {PROMPT_FILE}")
    print("\n[*] Python's view of files in Prompts Directory:")

    try:
        prompt_dir = os.path.join(BASE_DIR, "prompts")
        if not os.path.exists(prompt_dir):
            print(f"    [ERROR] Prompts directory not found at {prompt_dir}")
        else:
            files = os.listdir(prompt_dir)
            for f in files:
                if "prompt" in f.lower():
                    print(f"    ---> SUSPECT FOUND: '{f}'")
                else:
                    print(f"    - {f}")
    except Exception as e:
        print(f"    [ERROR] Could not read directory: {e}")
    print("================================================================\n")

    print("[STEP 1] Loading prompt template...")
    if not os.path.exists(PROMPT_FILE):
        print(f"[FATAL ERROR] The exact file '{PROMPT_FILE}' does not exist according to Python.")
        return

    with open(PROMPT_FILE, "r", encoding="utf-8") as pf:
        prompt_template = pf.read()

    print("[STEP 2] Fetching live movies for title cleaning...")
    live_movies_map = get_live_movies_map()

    if not live_movies_map:
        print("[ERROR] No live movies found. Exiting.")
        return

    print("\n[STEP 3] Running Gemini cleaning pipeline...")
    for slug, search_titles in live_movies_map.items():
        review_file = os.path.join(BASE_DIR, "data", "reviews", f"reviews_{slug}.json")
        if os.path.exists(review_file):
            process_cleaning_for_movie(review_file, prompt_template, search_titles)

if __name__ == "__main__":
    main()
