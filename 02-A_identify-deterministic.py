#!/usr/bin/env python3
"""
04-B_adjudicate.py
Semantically evaluates extracted article text via the Google Gemini API
to verify if the content is a genuine movie review.
Before invoking Gemini (and before the TPM cooldown), extracts the <title> tag
on the fly from data/webpages/<slug>/webpage_<pub_id>_<slug>.html and checks it
against 02-A's exact NEGATIVE_PHRASES list.
- On YES: updates 'webpage_content_adjudication' to 'YES', marks the confirmed
  URL as 'Y', and closes out all other URLs (including TBD runner-ups) as 'N'
  in searches_<slug>.json.
- On NO (either deterministic <title> rejection or Gemini NO): runs a unified
  rollback that flips ONLY the rejected URL to 'N' (preserving TBD runner-ups),
  resets publisher fields in reviews_<slug>.json, and deletes the bad HTML/TXT.
"""

import builtins
import html
import os
import re
import json
import glob
import time
import sys
import traceback
from datetime import datetime

try:
    from google import genai
    from google.genai import types
    from google.genai import errors
except ImportError:
    print("[FATAL ERROR] google-genai package is missing. Run: pip install google-genai")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Global Print Override for Real-Time CI/CD Streaming
# ---------------------------------------------------------------------------
def print(*args, **kwargs):
    kwargs['flush'] = True
    builtins.print(*args, **kwargs)

# -----------------------------------------------------------------------------
# Configuration
# -----------------------------------------------------------------------------
BASE_DIR = os.getcwd()
REVIEWS_DIR = os.path.join(BASE_DIR, "data", "reviews")
WEBCONTENT_DIR = os.path.join(BASE_DIR, "data", "webcontent")
WEBPAGES_DIR = os.path.join(BASE_DIR, "data", "webpages")
SEARCHES_DIR = os.path.join(BASE_DIR, "data", "searches")
LOGS_DIR = os.path.join(BASE_DIR, "logs")
PROMPTS_DIR = os.path.join(BASE_DIR, "prompts")
PROMPT_FILE = os.path.join(PROMPTS_DIR, "adjudicate_review.txt")

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

if not GEMINI_API_KEY:
    print("[FATAL ERROR] GEMINI_API_KEY environment variable is not set.")
    sys.exit(1)

client = genai.Client(api_key=GEMINI_API_KEY)

MODEL_CONFIG = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite"
]

# Exact NEGATIVE_PHRASES list copied from 02-A_identify-deterministic.py
NEGATIVE_PHRASES = [
    "compilation", "roundup", "video", "podcast", "twitter", "reddit",
    "explained", "ending explained", "ending", "analysis", "breakdown",
    "box office", "collection", "trailer", "teaser", "cast", "songs",
    "soundtrack", "ott", "streaming", "preview", "first look", "featurette",
    "reaction", "reactions", "live updates", "release highlights",
    "release date", "review and"
]

# Enforced Structured Output Schema for Gemini 3.x Flash-Lite
RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "is_movie_review": {
            "type": "STRING",
            "enum": ["YES", "NO"]
        }
    },
    "required": ["is_movie_review"]
}

TPM_COOLDOWN_SECONDS = 60

# -----------------------------------------------------------------------------
# Pipeline Metric Tracker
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

# -----------------------------------------------------------------------------
# Utility Functions
# -----------------------------------------------------------------------------
def clean_json_response(raw_text):
    """Removes markdown code blocks if the model wrapped the JSON."""
    clean_text = raw_text.strip()
    if clean_text.startswith("```json"):
        clean_text = clean_text[7:]
    elif clean_text.startswith("```"):
        clean_text = clean_text[3:]
    if clean_text.endswith("```"):
        clean_text = clean_text[:-3]
    return clean_text.strip()

def save_json_atomic(file_path: str, payload: dict, label: str):
    """Writes JSON safely via a temporary file + atomic replace."""
    tmp_path = f"{file_path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=4, ensure_ascii=False)
        os.replace(tmp_path, file_path)
    except Exception as e:
        print(f"[ERROR] Could not save {label} ({file_path}): {e}")
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

def extract_html_title(html_file: str) -> str:
    """Extracts and cleans the <title> tag on the fly from a saved webpage HTML file."""
    if not html_file or not os.path.exists(html_file):
        return ""
    try:
        with open(html_file, "r", encoding="utf-8", errors="ignore") as f:
            raw_html = f.read()
        match = re.search(r'<title\b[^>]*>(.*?)</title>', raw_html, flags=re.IGNORECASE | re.DOTALL)
        if not match:
            return ""
        decoded = html.unescape(match.group(1))
        return " ".join(decoded.split()).strip()
    except Exception as e:
        print(f"      [WARNING] Could not extract <title> from {os.path.basename(html_file)}: {e}")
        return ""

def find_negative_phrase(raw_title: str):
    """
    Mirrors 02-A's exact negative phrase check (allowing 'review and rating').
    Returns the matched phrase or None.
    """
    if not raw_title:
        return None
    title_lower = raw_title.lower()
    normalized_title = " ".join(re.sub(r'[^a-z0-9\s]', ' ', title_lower).split())
    padded_title = f" {normalized_title} "
    for neg in NEGATIVE_PHRASES:
        if neg == "review and":
            if re.search(r' review and (?!rating )', padded_title):
                return neg
            continue
        if f" {neg} " in padded_title:
            return neg
    return None

def call_gemini_api(model_name, prompt):
    """Executes a single structured JSON text generation call to the specified Gemini model."""
    try:
        response = client.models.generate_content(
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=RESPONSE_SCHEMA
            )
        )

        if not getattr(response, "candidates", None) or not response.candidates:
            print(f"      [DEBUG ERROR] API call succeeded on {model_name}, but candidates payload is empty.")
            return None

        text_val = response.text
        if text_val and text_val.strip():
            return text_val
        else:
            finish_reason = response.candidates[0].finish_reason if response.candidates else "Unknown"
            print(f"      [DEBUG ERROR] Model {model_name} returned empty text. Candidate finish reason: {finish_reason}")

    except errors.APIError as e:
        print(f"      [API ERROR on {model_name}]: Code: {getattr(e, 'code', 'N/A')}, Message: {getattr(e, 'message', str(e))}")
    except Exception as e:
        print(f"      [UNEXPECTED ERROR on {model_name}]: {type(e).__name__}: {str(e)}")
        print(f"      [TRACEBACK]: {traceback.format_exc().strip().replace(chr(10), ' | ')}")

    return None

def update_search_is_review(searches_data: dict, pub_id: str, target_url: str, new_status: str) -> bool:
    """Updates is_review for ALL matching URL entries in searches_<slug>.json. Returns True if modified."""
    if not target_url or target_url in ["PENDING", "NA", ""]:
        return False
    target_clean = str(target_url).strip()
    modified = False
    for spub in searches_data.get("publishers", []):
        if spub.get("publisher_id") == pub_id:
            for res in spub.get("results", []):
                if str(res.get("url", "")).strip() == target_clean:
                    if res.get("is_review") != new_status:
                        res["is_review"] = new_status
                        modified = True
            break
    return modified

def close_publisher_bucket_on_yes(searches_data: dict, pub_id: str, confirmed_url: str) -> bool:
    """
    On YES adjudication: marks the confirmed URL as 'Y' and closes out
    ALL other URLs in that publisher's bucket (including TBD runner-ups) as 'N'.
    """
    if not confirmed_url or confirmed_url in ["PENDING", "NA", ""]:
        return False
    target_clean = str(confirmed_url).strip()
    modified = False
    for spub in searches_data.get("publishers", []):
        if spub.get("publisher_id") == pub_id:
            for res in spub.get("results", []):
                res_url = str(res.get("url", "")).strip()
                desired_state = "Y" if res_url == target_clean else "N"
                if res.get("is_review") != desired_state:
                    res["is_review"] = desired_state
                    modified = True
            break
    return modified

def rollback_rejected_publisher(
    pub: dict,
    data: dict,
    json_path: str,
    searches_data: dict,
    searches_path: str,
    pub_id: str,
    movie_slug: str,
    content_file: str,
    html_file: str
):
    """
    Unified rollback for both deterministic <title> rejections and Gemini NO verdicts:
    1. Flips ONLY the rejected URL to 'N' in searches_<slug>.json (preserving TBD runner-ups).
    2. Resets publisher fields in reviews_<slug>.json and flushes to disk.
    3. Deletes physical HTML and TXT files after state is safely persisted.
    """
    current_url = pub.get("review_url")

    # 1. FLIP ONLY THE REJECTED URL TO 'N' IN SEARCHES LEDGER
    if update_search_is_review(searches_data, pub_id, current_url, "N"):
        save_json_atomic(searches_path, searches_data, "searches ledger")
        print(f"      [SEARCH CACHE] Flipped rejected URL to 'N' in searches_{movie_slug}.json (TBD runner-ups preserved)")

    # 2. PRECISE ROLLBACK OF STATE MACHINE (Flush BEFORE deleting files)
    pub["review_url"] = "PENDING"
    pub["review_title"] = "PENDING"
    pub["review_source"] = "PENDING"
    pub["classified_by"] = "PENDING"

    pub["webpage_download"] = "PENDING"
    pub["webpage_content_extraction"] = "PENDING"
    pub["webpage_content_adjudication"] = "NOT_NEEDED"
    pub.pop("webpage_extraction_successful", None)
    pub.pop("content_adjudication", None)

    pub["article_title"] = "PENDING"
    pub["clean_title"] = "PENDING"
    pub["highlighted_title"] = "PENDING"
    pub["jsonld_critic_name"] = "PENDING"
    pub["jsonld_star_rating"] = "PENDING"
    pub["ai_metadata_parsing_attempts"] = 0
    pub["ai_critic_name"] = "NOT_NEEDED"
    pub["ai_star_rating"] = "NOT_NEEDED"
    pub["ai_sentiment_category"] = "NOT_NEEDED"

    save_json_atomic(json_path, data, "reviews file")

    # 3. DELETE PHYSICAL FILES AFTER STATE IS SAFELY PERSISTED
    if os.path.exists(content_file):
        os.remove(content_file)
        print(f"      [FILE SYSTEM] Deleted bad text file: {os.path.basename(content_file)}")

    if os.path.exists(html_file):
        os.remove(html_file)
        print(f"      [FILE SYSTEM] Deleted bad HTML file: {os.path.basename(html_file)}")

def process_single_movie(json_path: str, prompt_template: str, rate_limit_state: dict):
    """Processes adjudication for a single movie's JSON file."""
    print("\n" + "=" * 80)
    print(f" CONTENT ADJUDICATION FOR: {json_path}")
    print("=" * 80)

    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        print(f"[ERROR] Could not read {json_path}: {e}")
        return

    movie_name = data.get("movie", {}).get("name")
    movie_slug = data.get("movie", {}).get("slug")
    if not movie_slug or not movie_name:
        print(f"[ERROR] Missing 'slug' or 'name' in {json_path}. Skipping.")
        return

    html_dir = os.path.join(WEBPAGES_DIR, movie_slug)
    content_dir = os.path.join(WEBCONTENT_DIR, movie_slug)
    movie_logs_dir = os.path.join(LOGS_DIR, f"logs_{movie_slug}")
    script_log_path = os.path.join(movie_logs_dir, "04-B_adjudicate.json")
    os.makedirs(movie_logs_dir, exist_ok=True)

    # -------------------------------------------------------------------------
    # Load Main Searches Ledger (To maintain pure 'TBD' / 'Y' / 'N' states)
    # -------------------------------------------------------------------------
    searches_path = os.path.join(SEARCHES_DIR, f"searches_{movie_slug}.json")
    searches_data = {}
    if os.path.exists(searches_path):
        try:
            with open(searches_path, "r", encoding="utf-8") as sf:
                searches_data = json.load(sf)
        except json.JSONDecodeError:
            pass

    publishers = data.get("publishers", [])

    earlier_completed = 0
    earlier_pending = 0

    for pub in publishers:
        if pub.get("classified_by") == "AI" and pub.get("webpage_content_extraction") == "SUCCESS":
            adj_status = pub.get("webpage_content_adjudication", "PENDING")
            if adj_status in ["YES", "NO"]:
                earlier_completed += 1
            else:
                earlier_pending += 1

    tracker = PipelineTracker("Content Adjudicated", earlier_completed, earlier_pending)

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

    for pub in publishers:
        pub_id = pub.get("publisher_id")
        pub_name = pub.get("publisher_name")
        classified_by = pub.get("classified_by")
        content_extracted_status = pub.get("webpage_content_extraction", "PENDING")
        adj_status = pub.get("webpage_content_adjudication", "PENDING")

        # Execution Gate: Target AI classified + successfully EXTRACTED text
        if classified_by != "AI" or content_extracted_status != "SUCCESS":
            continue

        if adj_status in ["YES", "NO"]:
            print(f"  [SKIP] {pub_name} already adjudicated ({adj_status}).")
            continue

        content_file = os.path.join(content_dir, f"content_{pub_id}_{movie_slug}.txt")
        html_file = os.path.join(html_dir, f"webpage_{pub_id}_{movie_slug}.html")

        if not os.path.exists(content_file):
            print(f"  [WARNING] Content file missing for {pub_name}. Resetting webpage_content_extraction to PENDING.")
            pub["webpage_content_extraction"] = "PENDING"
            save_json_atomic(json_path, data, "reviews file")
            continue

        print(f"\n--- Adjudicating {pub_name} ---")
        movie_log_entry["processed"] += 1

        # ---------------------------------------------------------------------
        # Pre-LLM Deterministic Check: HTML <title> vs 02-A NEGATIVE_PHRASES
        # Runs BEFORE TPM cooldown so flagged non-reviews cost 0s and 0 tokens.
        # ---------------------------------------------------------------------
        html_title = extract_html_title(html_file)
        if html_title:
            matched_neg = find_negative_phrase(html_title)
            if matched_neg:
                print(f"  [DETERMINISTIC REJECT] HTML <title> matched negative phrase '{matched_neg}': {html_title}")
                print(f"  [SKIPPING LLM] Initiating unified rollback without Gemini call.")

                rollback_rejected_publisher(
                    pub=pub,
                    data=data,
                    json_path=json_path,
                    searches_data=searches_data,
                    searches_path=searches_path,
                    pub_id=pub_id,
                    movie_slug=movie_slug,
                    content_file=content_file,
                    html_file=html_file
                )

                tracker.add_success()
                movie_log_entry["success"] += 1
                movie_log_entry["publisher_details"][pub_id] = {
                    "status": "SUCCESS",
                    "adjudication": "NO",
                    "model": "DETERMINISTIC_HTML_TITLE",
                    "matched_phrase": matched_neg,
                    "html_title": html_title,
                    "action": "Rollback, Flipped to N, Files Deleted"
                }
                continue

        # Enforce TPM cool-off BEFORE the next API call (avoids trailing sleep after final publisher)
        last_success = rate_limit_state.get("last_success_time")
        if last_success is not None:
            elapsed = time.time() - last_success
            remaining = TPM_COOLDOWN_SECONDS - elapsed
            if remaining > 0:
                print(f"      [RATE LIMIT] Sleeping {remaining:.1f}s to respect {TPM_COOLDOWN_SECONDS}s TPM buffer...")
                time.sleep(remaining)

        try:
            with open(content_file, "r", encoding="utf-8") as f:
                article_text = f.read()

            # Truncate text strictly to 25,000 characters to cap payloads at ~6,250 tokens
            if len(article_text) > 25000:
                article_text = article_text[:25000] + "\n...[TRUNCATED]"

            prompt = prompt_template.replace("{MOVIE_TITLE}", movie_name)\
                                    .replace("{ARTICLE_TEXT}", article_text)

            raw_response = None
            used_model = None
            MAX_LOOPS = 3

            for attempt in range(1, MAX_LOOPS + 1):
                for idx, model_name in enumerate(MODEL_CONFIG):
                    print(f"      [Attempting Model: {model_name} (Loop {attempt}/{MAX_LOOPS})]")
                    raw_response = call_gemini_api(model_name, prompt)
                    if raw_response:
                        used_model = model_name
                        break
                    if idx < len(MODEL_CONFIG) - 1:
                        print(f"      [API FAILURE] {model_name} failed. Waiting 10 seconds before fallback...")
                        time.sleep(10)

                if raw_response:
                    break

                if attempt < MAX_LOOPS:
                    print("      [RETRYING] Waiting 10 seconds before restarting model cascade loop...")
                    time.sleep(10)

            # Resolution & State Machine Updates
            if raw_response:
                rate_limit_state["last_success_time"] = time.time()
                clean_response = clean_json_response(raw_response)

                try:
                    parsed_json = json.loads(clean_response)
                    is_review = str(parsed_json.get("is_movie_review", "")).strip().upper()
                    current_url = pub.get("review_url")

                    if is_review == "YES":
                        print(f"  [SUCCESS] Adjudicated via {used_model}: YES")

                        pub["webpage_content_adjudication"] = "YES"
                        pub.pop("content_adjudication", None)

                        # Unlock Downstream Scripts
                        pub["ai_critic_name"] = "PENDING"
                        pub["ai_star_rating"] = "PENDING"
                        pub["ai_sentiment_category"] = "PENDING"

                        save_json_atomic(json_path, data, "reviews file")

                        # Mark confirmed URL as 'Y' and close out all other URLs (including TBD runner-ups) as 'N'
                        if close_publisher_bucket_on_yes(searches_data, pub_id, current_url):
                            save_json_atomic(searches_path, searches_data, "searches ledger")
                            print(f"      [SEARCH CACHE] Confirmed URL as 'Y' and closed all other URLs as 'N' in searches_{movie_slug}.json")

                        tracker.add_success()
                        movie_log_entry["success"] += 1
                        movie_log_entry["publisher_details"][pub_id] = {
                            "status": "SUCCESS",
                            "adjudication": "YES",
                            "model": used_model
                        }

                    elif is_review == "NO":
                        print(f"  [SUCCESS] Adjudicated via {used_model}: NO (Not a review. Rollback initiated.)")

                        rollback_rejected_publisher(
                            pub=pub,
                            data=data,
                            json_path=json_path,
                            searches_data=searches_data,
                            searches_path=searches_path,
                            pub_id=pub_id,
                            movie_slug=movie_slug,
                            content_file=content_file,
                            html_file=html_file
                        )

                        tracker.add_success()
                        movie_log_entry["success"] += 1
                        movie_log_entry["publisher_details"][pub_id] = {
                            "status": "SUCCESS",
                            "adjudication": "NO",
                            "model": used_model,
                            "action": "Rollback, Flipped to N, Files Deleted"
                        }

                    else:
                        print(f"  [FAILED] Model {used_model} returned valid JSON but missing/invalid 'is_movie_review' key. Output: {parsed_json}")
                        tracker.add_failure()
                        movie_log_entry["failure"] += 1
                        movie_log_entry["publisher_details"][pub_id] = {
                            "status": "FAILED",
                            "reason": "Missing/Invalid Key in JSON"
                        }

                except json.JSONDecodeError as e:
                    print(f"  [FAILED] JSON Decode Error on {used_model}: {e}. Raw model output was: {raw_response}")
                    tracker.add_failure()
                    movie_log_entry["failure"] += 1
                    movie_log_entry["publisher_details"][pub_id] = {
                        "status": "FAILED",
                        "reason": "JSON Decode Error"
                    }

            else:
                print(f"  [FAILED] Publisher exhausted all {MAX_LOOPS} loops of the model cascade.")
                tracker.add_failure()
                movie_log_entry["failure"] += 1
                movie_log_entry["publisher_details"][pub_id] = {
                    "status": "FAILED",
                    "reason": "Cascade Exhausted"
                }

        except Exception as e:
            print(f"  [ERROR] File processing or systemic failure on {pub_name}: {e}")
            tracker.add_failure()
            movie_log_entry["failure"] += 1
            movie_log_entry["publisher_details"][pub_id] = {
                "status": "FAILED",
                "reason": str(e)
            }

    # Finalize Log
    movie_log_entry["new_completed"] = earlier_completed + movie_log_entry["success"]
    movie_log_entry["new_pending"] = earlier_pending - movie_log_entry["success"]

    script_log_data = {}
    if os.path.exists(script_log_path) and os.path.getsize(script_log_path) > 0:
        try:
            with open(script_log_path, "r", encoding="utf-8") as lf:
                script_log_data = json.load(lf)
        except json.JSONDecodeError:
            pass

    timestamp = datetime.now().astimezone().isoformat()
    script_log_data[timestamp] = movie_log_entry
    save_json_atomic(script_log_path, script_log_data, "script log")

    tracker.print_summary()


def main():
    print("=" * 80)
    print(" 04-B: AI CONTENT ADJUDICATION")
    print("=" * 80)

    if not os.path.exists(PROMPT_FILE):
        print(f"[FATAL ERROR] Prompt file missing: {PROMPT_FILE}")
        sys.exit(1)

    with open(PROMPT_FILE, "r", encoding="utf-8") as f:
        prompt_template = f.read()

    target_files = glob.glob(os.path.join(REVIEWS_DIR, "reviews_*.json"))

    if not target_files:
        print("[ERROR] No JSON files found in data/reviews/ directory.")
        return

    print(f"[INFO] Found {len(target_files)} movie review file(s) for adjudication.")

    rate_limit_state = {"last_success_time": None}

    for json_path in target_files:
        process_single_movie(json_path, prompt_template, rate_limit_state)

    print("\n" + "=" * 40)
    print(" ALL ADJUDICATIONS COMPLETED")
    print("=" * 40)

if __name__ == "__main__":
    main()
