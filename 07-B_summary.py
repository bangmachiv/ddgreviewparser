#!/usr/bin/env python3
"""
07-B_json_summary.py
Extracts a clean, finalized JSON summary for each active movie.
Enforces the Execution Gate, strictly excludes eligible publishers missing
both a valid star rating and a valid sentiment label (logging them as errors),
and cascades ratings, critic names, and review titles (including highlighted titles).
Outputs to: data/output/json/summary_<slug>.json
Logs to: logs/logs_<slug>/07-B_json_summary.json
"""

import builtins
import glob
import json
import math
import os
from datetime import datetime

# -----------------------------------------------------------------------------
# Global Print Override for Real-Time CI/CD Streaming
# -----------------------------------------------------------------------------
def print(*args, **kwargs):
    kwargs["flush"] = True
    builtins.print(*args, **kwargs)

# -----------------------------------------------------------------------------
# Configuration
# -----------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REVIEWS_DIR = os.path.join(BASE_DIR, "data", "reviews")
MOVIES_FILE = os.path.join(BASE_DIR, "data", "movies", "movies-live-today.json")
OUTPUT_DIR = os.path.join(BASE_DIR, "data", "output", "json")
LOGS_DIR = os.path.join(BASE_DIR, "logs")

VALID_CATEGORIES = {"GOOD", "NEUTRAL", "BAD", "POSITIVE", "MIXED", "NEGATIVE"}
BAD_VALUES = {"", "NA", "NULL", "NONE", "FAILED", "PENDING", "NOT_NEEDED"}

# -----------------------------------------------------------------------------
# Eligibility & Helper Functions
# -----------------------------------------------------------------------------
def is_publisher_eligible(pub):
    review_url = str(pub.get("review_url") or "").strip()
    download_status = str(
        pub.get("webpage_download", pub.get("webpage_extraction_successful", "PENDING")) or ""
    ).strip().upper()
    classified_by = str(pub.get("classified_by") or "").strip().upper()
    adjudication_status = str(pub.get("webpage_content_adjudication") or "").strip().upper()

    if download_status != "SUCCESS" or review_url.upper() in BAD_VALUES:
        return False
    if classified_by != "AI":
        return True
    return adjudication_status == "YES"

def parse_rating(val):
    if val is None:
        return None
    val_str = str(val).strip()
    if val_str.upper() in BAD_VALUES or "could not find" in val_str.lower():
        return None
    try:
        rating_val = float(val_str)
        return rating_val if math.isfinite(rating_val) else None
    except ValueError:
        return None

def parse_text(val):
    if val is None:
        return ""
    val_str = str(val).strip()
    if val_str.upper() in BAD_VALUES:
        return ""
    return val_str

def get_live_movie_slugs():
    slugs = []
    if os.path.exists(MOVIES_FILE):
        with open(MOVIES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            items = data if isinstance(data, list) else data.get("movies", [])
            for item in items:
                if isinstance(item, dict) and "slug" in item:
                    slugs.append(item["slug"])
    else:
        for p in glob.glob(os.path.join(REVIEWS_DIR, "reviews_*.json")):
            base = os.path.basename(p)
            slugs.append(base.replace("reviews_", "").replace(".json", ""))
    return list(dict.fromkeys(slugs))

# -----------------------------------------------------------------------------
# Main Extraction Logic
# -----------------------------------------------------------------------------
def process_movie_summary(slug):
    review_path = os.path.join(REVIEWS_DIR, f"reviews_{slug}.json")

    if not os.path.exists(review_path):
        print(f"[WARN] No review file found for {slug}. Skipping.")
        return

    with open(review_path, "r", encoding="utf-8") as f:
        rdata = json.load(f)

    movie = rdata.get("movie", {})
    movie_name = str(movie.get("name", "Unknown Movie")).strip()
    release_date = str(movie.get("date", "Unknown Date")).strip()

    summary_data = {
        "movie_name": movie_name,
        "release_date": release_date,
        "publishers": []
    }

    source_counts = {"JSONLD": 0, "AI_HTML": 0, "AI_LABEL": 0}
    missing_rating_errors = []

    for pub in rdata.get("publishers", []):
        if not is_publisher_eligible(pub):
            continue

        pub_name = str(pub.get("publisher_name", "")).strip() or str(pub.get("publisher_id", "Unknown")).strip()

        # 1. Parse Potential Rating & Label Data
        raw_ld_rating = pub.get("jsonld_star_rating")
        raw_ai_rating = pub.get("ai_star_rating")
        raw_ai_cat = pub.get("ai_sentiment_category")

        ld_rating = parse_rating(raw_ld_rating)
        ai_rating = parse_rating(raw_ai_rating)
        ai_cat = str(raw_ai_cat or "").strip().upper()

        has_star_rating = (ld_rating is not None) or (ai_rating is not None)
        has_label = ai_cat in VALID_CATEGORIES

        # 2. Strict Gate: Exclude publisher & log ERROR if BOTH star rating and label are missing
        if not has_star_rating and not has_label:
            error_entry = {
                "publisher_id": str(pub.get("publisher_id", "")).strip(),
                "publisher_name": pub_name,
                "jsonld_star_rating": raw_ld_rating,
                "ai_star_rating": raw_ai_rating,
                "ai_sentiment_category": raw_ai_cat
            }
            missing_rating_errors.append(error_entry)
            print(
                f"[ERROR] [{slug}] Excluded publisher '{pub_name}' from summary JSON: "
                f"missing both star rating (jsonld={raw_ld_rating!r}, ai={raw_ai_rating!r}) "
                f"and valid sentiment label (ai_sentiment_category={raw_ai_cat!r})."
            )
            continue

        # 3. Cascade Rating & Source
        if ld_rating is not None:
            final_rating = ld_rating
            rating_source = "JSONLD"
        elif ai_rating is not None:
            final_rating = ai_rating
            rating_source = "AI_HTML"
        else:
            final_rating = ai_cat
            rating_source = "AI_LABEL"

        source_counts[rating_source] += 1

        # 4. Cascade Critic
        ld_critic = parse_text(pub.get("jsonld_critic_name"))
        ai_critic = parse_text(pub.get("ai_critic_name"))
        final_critic = ld_critic if ld_critic else ai_critic

        # 5. Get Best Available Review Title & Highlighted Title
        review_title = parse_text(pub.get("clean_title")) or parse_text(pub.get("article_title"))
        highlighted_title = parse_text(pub.get("highlighted_title"))

        # 6. Append to Summary
        summary_data["publishers"].append({
            "Name": pub_name,
            "Review": review_title,
            "Highlighted_Review": highlighted_title,
            "Rating": final_rating,
            "Critic": final_critic,
            "URL": str(pub.get("review_url", "")).strip(),
            "Rating_Source": rating_source
        })

    # 7. Save the Output JSON
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    out_path = os.path.join(OUTPUT_DIR, f"summary_{slug}.json")

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(summary_data, f, indent=4, ensure_ascii=False)

    print(
        f"[SUCCESS] Saved JSON summary for {slug} with {len(summary_data['publishers'])} valid publishers "
        f"(JSONLD: {source_counts['JSONLD']}, AI_HTML: {source_counts['AI_HTML']}, AI_LABEL: {source_counts['AI_LABEL']}; "
        f"Excluded/Errors: {len(missing_rating_errors)})."
    )

    # 8. Append Run Metrics to Structured Log
    log_dir = os.path.join(LOGS_DIR, f"logs_{slug}")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "07-B_json_summary.json")

    script_log_data = {}
    if os.path.exists(log_path) and os.path.getsize(log_path) > 0:
        try:
            with open(log_path, "r", encoding="utf-8") as lf:
                script_log_data = json.load(lf)
        except json.JSONDecodeError:
            pass

    script_log_data[datetime.now().astimezone().isoformat()] = {
        "movie_slug": slug,
        "total_publishers": len(summary_data["publishers"]),
        "rating_sources": source_counts,
        "excluded_missing_rating_and_label_count": len(missing_rating_errors),
        "excluded_missing_rating_and_label": missing_rating_errors
    }

    try:
        with open(log_path, "w", encoding="utf-8") as lf:
            json.dump(script_log_data, lf, ensure_ascii=False, indent=4)
    except Exception as e:
        print(f"[ERROR] Could not write log file {log_path}: {e}")

def main():
    print("=" * 60)
    print(" 07-B - GENERATING JSON SUMMARIES")
    print("=" * 60)

    slugs = get_live_movie_slugs()
    if not slugs:
        print("[ERROR] No movie slugs found to process.")
        return

    for slug in slugs:
        process_movie_summary(slug)

    print("=" * 60)

if __name__ == "__main__":
    main()
