#!/usr/bin/env python3
"""
08_pipeline-live.py
Collects metrics from logs and reviews data to produce:
1. A tabular per-script execution table split across two lines to prevent wrapping.
2. The Final News Status count breakdown.
Outputs to console and saves to logs/logs_<slug>/pipeline_<slug>/run_<timestamp>.txt.
"""

import json
import os
import glob
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOGS_DIR = os.path.join(BASE_DIR, "logs")
REVIEWS_DIR = os.path.join(BASE_DIR, "data", "reviews")
MOVIES_FILE = os.path.join(BASE_DIR, "data", "movies", "movies-live-today.json")

# Sequence of pipeline scripts that log metrics
PIPELINE_STAGES = [
    ("01-A_search-ddgs", "01-A_search-ddgs.json"),
    ("01-B_search-travily", "01-B_search-tavily.json"),
    ("02-A_identify-deterministic", "02-A_identify.json"),
    ("02-B_identify-ai", "02-B_identify-ai.json"),
    ("03_download", "03_download.json"),
    ("04-A_content", "04-A_content.json"),
    ("04-B_adjudicate", "04-B_adjudicate.json"),
    ("05-A_titles", "05-A_titles.json"),
    ("05-B_clean", "05-B_clean.json"),
    ("05-C_highlight", "05-C_highlight.json"),
    ("06-A_metadata-jsonld", "06-A_metadata-jsonld.json"),
    ("06-B_metadata-ai", "06-B_metadata-ai.json"),
    ("06-C_label", "06-C_label.json"),
    ("07-A_wsap", "07-A_output-wsap.json"),
    ("07-B_summary", "07-B_json_summary.json"),
]

VALID_CATEGORIES = ["GOOD", "NEUTRAL", "BAD", "POSITIVE", "MIXED", "NEGATIVE"]

def is_valid(val):
    if val is None:
        return False
    clean = str(val).strip().upper()
    return clean not in ["", "PENDING", "FAILED", "NA", "NOT_NEEDED", "NULL"]

def is_valid_number(val):
    if not is_valid(val):
        return False
    try:
        float(val)
        return True
    except ValueError:
        return False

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

def extract_latest_log_metrics(log_path, total_pubs=0, rdata=None, stage_name=""):
    run = {}
    if os.path.exists(log_path) and os.path.getsize(log_path) > 0:
        try:
            with open(log_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data:
                latest_ts = sorted(data.keys())[-1]
                run = data[latest_ts]
        except Exception:
            pass

    # 1. 07-A & 07-B Custom Parsing
    if "total_reviews_formatted" in run:
        success = run.get("total_reviews_formatted", 0)
        processed = total_pubs
        had_to_do = total_pubs
        failure = processed - success
        return had_to_do, processed, failure, success

    if "total_publishers" in run:
        success = run.get("total_publishers", 0)
        processed = total_pubs
        had_to_do = total_pubs
        failure = processed - success
        return had_to_do, processed, failure, success

    # 2. Greedy Alias Parsing for 01-06
    def get_first(keys):
        for k in keys:
            if k in run:
                return run[k]
        return 0

    had_to_do = get_first(["earlier_pending", "pending", "targets", "target_publishers", "publishers_attempted", "publishers_evaluated"])
    processed = get_first(["processed", "attempted", "publishers_attempted", "searches", "searches_performed", "publishers_evaluated"])
    success = get_first(["success", "succeeded", "publishers_succeeded", "found", "results", "matches_found"])
    failure = get_first(["failure", "failed", "publishers_failed", "errors", "no_matches_found"])

    # 3. Legacy 01_search fallback
    if "01_search" in stage_name and processed == 0 and success == 0 and rdata:
        search_results = rdata.get("Search results")
        if search_results is not None:
            had_to_do = 1
            processed = 1
            success = search_results
            failure = 0

    if not run and "01_search" not in stage_name:
        return None

    return had_to_do, processed, failure, success

def pad_num(val):
    """Returns a zero-padded string for integers, or passes through raw strings (e.g., '--')."""
    return f"{val:02d}" if isinstance(val, int) else str(val)

def process_slug(slug):
    movie_logs_dir = os.path.join(LOGS_DIR, f"logs_{slug}")
    review_path = os.path.join(REVIEWS_DIR, f"reviews_{slug}.json")

    total_pubs = 0
    rdata = {}
    if os.path.exists(review_path):
        with open(review_path, "r", encoding="utf-8") as f:
            rdata = json.load(f)
        total_pubs = len(rdata.get("publishers", []))

    # --- 1. Tabular Execution Data ---
    stage_rows = []
    for idx, (stage_name, log_filename) in enumerate(PIPELINE_STAGES, start=1):
        log_file = os.path.join(movie_logs_dir, log_filename)
        metrics = extract_latest_log_metrics(log_file, total_pubs, rdata, stage_name)

        stage_rows.append(f"{idx:02d}. {stage_name}")

        if metrics:
            had, proc, fail, succ = metrics
            stage_rows.append(f"{pad_num(had)} | {pad_num(proc)} | {pad_num(fail)} | {pad_num(succ)}")
        else:
            stage_rows.append("-- | -- | -- | --")

    # --- 2. Final News Status Counts ---
    status_counts = {
        "Urls identified": 0,
        "Html Downloaded": 0,
        "Extracted titles": 0,
        "Cleaned titles": 0,
        "Highlight titles": 0,
        "Jsonld rated": 0,
        "Ai rated": 0,
        "Ai labeled": 0,
    }

    if rdata:
        for pub in rdata.get("publishers", []):
            if is_valid(pub.get("review_url")):
                status_counts["Urls identified"] += 1

            dl_ok = pub.get("webpage_download", pub.get("webpage_extraction_successful"))
            if dl_ok is True or str(dl_ok).strip().upper() in ["SUCCESS", "Y", "YES", "TRUE"]:
                status_counts["Html Downloaded"] += 1

            if is_valid(pub.get("article_title")):
                status_counts["Extracted titles"] += 1

            if is_valid(pub.get("clean_title")):
                status_counts["Cleaned titles"] += 1

            ht = pub.get("highlighted_title", pub.get("clean_highlighted_title"))
            if is_valid(ht):
                status_counts["Highlight titles"] += 1

            if is_valid_number(pub.get("jsonld_star_rating")):
                status_counts["Jsonld rated"] += 1

            if is_valid_number(pub.get("ai_star_rating")):
                status_counts["Ai rated"] += 1

            ai_cat = str(pub.get("ai_sentiment_category", "")).strip().upper()
            if ai_cat in VALID_CATEGORIES:
                status_counts["Ai labeled"] += 1

    # --- 3. Build Formatted Output ---
    output_lines = []
    output_lines.append("=" * 45)
    output_lines.append(f" SUMMARY: {slug}")
    output_lines.append("=" * 45)
    output_lines.append("Script No & Name")
    output_lines.append("HTD | PRO | FAI | SUC")
    output_lines.append("-" * 45)
    output_lines.extend(stage_rows)
    output_lines.append("")
    output_lines.append("=" * 45)
    output_lines.append(" FINAL NEWS STATUS")
    output_lines.append("=" * 45)
    for label, count in status_counts.items():
        output_lines.append(f"{label:<22}: {pad_num(count)}")
    output_lines.append("=" * 45)

    report = "\n".join(output_lines)
    print("\n" + report + "\n")

    # --- 4. Write run log to target directory ---
    target_dir = os.path.join(movie_logs_dir, f"pipeline_{slug}")
    os.makedirs(target_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_file = os.path.join(target_dir, f"run_{ts}.txt")
    with open(out_file, "w", encoding="utf-8") as out_f:
        out_f.write(report)
    print(f"[SUMMARY] Saved run log to: {out_file}")

def main():
    slugs = get_live_movie_slugs()
    if not slugs:
        print("[ERROR] No movie slugs found to summarize.")
        return
    for slug in slugs:
        process_slug(slug)

if __name__ == "__main__":
    main()
