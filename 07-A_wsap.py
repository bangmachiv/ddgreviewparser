#!/usr/bin/env python3
"""
07-A_wsap.py
Generates an editorial, Unicode-styled WhatsApp summary of movie reviews.
Enforces the Execution Gate and reads from the finalized reviews JSON schema.
Cascades:
- Rating: jsonld_star_rating -> ai_star_rating -> ai_sentiment_category (Unrated)
- Critic: jsonld_critic_name -> ai_critic_name -> Blank
Writes output to data/output/wsap/wsap_<slug>.txt and logs to logs/logs_<slug>/07-A_output-wsap.json.
"""

import json
import sys
import os
import re
import math
import traceback
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LIVE_MOVIES_FILE = os.path.join(BASE_DIR, "data", "movies", "movies-live-today.json")
REVIEWS_DIR = os.path.join(BASE_DIR, "data", "reviews")
BAD_VALUES = {"", "NA", "NULL", "NONE", "FAILED", "PENDING", "NOT_NEEDED"}
DEVANAGARI_RE = re.compile(r'[\u0900-\u097F]')

# ---------------------------------------------------------------------------
# Devanagari -> Roman Transliterator (Zero-Dependency, for Hindi Critic Names)
# ---------------------------------------------------------------------------
DEV_VOWELS = {
    "अ": "a", "आ": "aa", "इ": "i", "ई": "ee", "उ": "u", "ऊ": "oo",
    "ऋ": "ri", "ए": "e", "ऐ": "ai", "ओ": "o", "औ": "au", "ऑ": "o",
}

DEV_MATRAS = {
    "ा": "a", "ि": "i", "ी": "i", "ु": "u", "ू": "u",
    "ृ": "ri", "े": "e", "ै": "ai", "ो": "o", "ौ": "au", "ॉ": "o", "ॅ": "e",
}

DEV_CONSONANTS = {
    "क": "k", "ख": "kh", "ग": "g", "घ": "gh", "ङ": "ng",
    "च": "ch", "छ": "chh", "ज": "j", "झ": "jh", "ञ": "ny",
    "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh", "ण": "n",
    "त": "t", "थ": "th", "द": "d", "ध": "dh", "न": "n",
    "प": "p", "फ": "ph", "ब": "b", "भ": "bh", "म": "m",
    "य": "y", "र": "r", "ल": "l", "व": "v",
    "श": "sh", "ष": "sh", "स": "s", "ह": "h",
    "क्ष": "ksh", "त्र": "tr", "ज्ञ": "gy",
}

DEV_NUKTA = {
    "क": "q", "ख": "kh", "ग": "gh", "ज": "z", "ड": "r", "ढ": "rh", "फ": "f",
}

def devanagari_to_roman(text: str) -> str:
    """Transliterates Devanagari text (e.g., Hindi critic names) to Roman."""
    if not text or not DEVANAGARI_RE.search(text):
        return text

    words = text.split()
    roman_words = []

    for word in words:
        out = []
        i = 0
        n = len(word)
        while i < n:
            ch = word[i]
            if ch in DEV_VOWELS:
                out.append(DEV_VOWELS[ch])
                i += 1
            elif ch in DEV_CONSONANTS:
                base = DEV_CONSONANTS[ch]
                # Check for Nukta
                if i + 1 < n and word[i + 1] == "़":
                    base = DEV_NUKTA.get(ch, base)
                    i += 1
                # Check what follows the consonant
                if i + 1 < n and word[i + 1] == "्":  # Halant (virama)
                    out.append(base)
                    i += 2
                elif i + 1 < n and word[i + 1] in DEV_MATRAS:
                    out.append(base + DEV_MATRAS[word[i + 1]])
                    i += 2
                else:
                    # Inherent 'a' with word-final schwa deletion
                    if i == n - 1:
                        out.append(base)
                    else:
                        out.append(base + "a")
                    i += 1
            elif ch in ("ं", "ँ"):
                out.append("n")
                i += 1
            elif ch == "ः":
                out.append("h")
                i += 1
            elif ch in ("\u200d", "\u200c"):  # ZWJ / ZWNJ
                i += 1
            else:
                out.append(ch)
                i += 1
        roman_words.append("".join(out))

    return " ".join(roman_words)

# ---------------------------------------------------------------------------
# Unicode Typography Helpers (Survives WhatsApp Copy-Paste)
# ---------------------------------------------------------------------------
SMALL_CAPS_MAP = {
    "a": "ᴀ", "b": "ʙ", "c": "ᴄ", "d": "ᴅ", "e": "ᴇ", "f": "ꜰ", "g": "ɢ",
    "h": "ʜ", "i": "ɪ", "j": "ᴊ", "k": "ᴋ", "l": "ʟ", "m": "ᴍ", "n": "ɴ",
    "o": "ᴏ", "p": "ᴘ", "q": "ǫ", "r": "ʀ", "s": "s", "t": "ᴛ", "u": "ᴜ",
    "v": "ᴠ", "w": "ᴡ", "x": "x", "y": "ʏ", "z": "ᴢ",
}

SUPERSCRIPT_MAP = {
    "a": "ᵃ", "b": "ᵇ", "c": "ᶜ", "d": "ᵈ", "e": "ᵉ", "f": "ᶠ", "g": "ᵍ",
    "h": "ʰ", "i": "ⁱ", "j": "ʲ", "k": "ᵏ", "l": "ˡ", "m": "ᵐ", "n": "ⁿ",
    "o": "ᵒ", "p": "ᵖ", "q": "q", "r": "ʳ", "s": "ˢ", "t": "ᵗ", "u": "ᵘ",
    "v": "ᵛ", "w": "ʷ", "x": "ˣ", "y": "ʸ", "z": "ᶻ",
    "0": "⁰", "1": "¹", "2": "²", "3": "³", "4": "⁴",
    "5": "⁵", "6": "⁶", "7": "⁷", "8": "⁸", "9": "⁹",
}

def to_bold_serif(text: str) -> str:
    """Converts ASCII letters/digits to Mathematical Bold Serif Unicode."""
    out = []
    for ch in text:
        o = ord(ch)
        if 65 <= o <= 90:        # A-Z
            out.append(chr(0x1D400 + (o - 65)))
        elif 97 <= o <= 122:     # a-z
            out.append(chr(0x1D41A + (o - 97)))
        elif 48 <= o <= 57:      # 0-9
            out.append(chr(0x1D7CE + (o - 48)))
        else:
            out.append(ch)
    return "".join(out)

def to_bold_sans(text: str) -> str:
    """Converts ASCII letters/digits to Mathematical Sans-Serif Bold Unicode."""
    out = []
    for ch in text:
        o = ord(ch)
        if 65 <= o <= 90:        # A-Z
            out.append(chr(0x1D5D4 + (o - 65)))
        elif 97 <= o <= 122:     # a-z
            out.append(chr(0x1D5EE + (o - 97)))
        elif 48 <= o <= 57:      # 0-9
            out.append(chr(0x1D7EC + (o - 48)))
        else:
            out.append(ch)
    return "".join(out)

def to_sans_italic(text: str) -> str:
    """Converts ASCII letters to Mathematical Sans-Serif Italic Unicode."""
    out = []
    for ch in text:
        o = ord(ch)
        if 65 <= o <= 90:        # A-Z
            out.append(chr(0x1D608 + (o - 65)))
        elif 97 <= o <= 122:     # a-z
            out.append(chr(0x1D622 + (o - 97)))
        else:
            out.append(ch)
    return "".join(out)

def to_sans_digits(val) -> str:
    """Converts ASCII digits to Mathematical Sans-Serif Digits (𝟢-𝟫)."""
    out = []
    for ch in str(val):
        o = ord(ch)
        if 48 <= o <= 57:
            out.append(chr(0x1D7E2 + (o - 48)))
        else:
            out.append(ch)
    return "".join(out)

def to_small_caps(text: str) -> str:
    """Converts ASCII letters to Small Caps Unicode."""
    return "".join(SMALL_CAPS_MAP.get(ch.lower(), ch) for ch in text)

def to_superscript(text: str) -> str:
    """Converts ASCII letters/digits to Superscript Unicode (preserves hyphens)."""
    return "".join(SUPERSCRIPT_MAP.get(ch.lower(), ch) for ch in text)

def format_review_count(count: int) -> str:
    label = "review" if count == 1 else "reviews"
    return f"{to_sans_digits(count)} {to_small_caps(label)}"

def format_headline_unicode(text: str) -> str:
    """
    - English *highlighted* spans -> Bold Sans-Serif Unicode.
    - Hindi (Devanagari) *highlighted* spans -> WhatsApp *bold* markers.
    - Non-highlighted Latin text -> Sans-Serif Italic Unicode (Devanagari untouched).
    - Wraps the full headline in ❝...❞.
    """
    parts = re.split(r'(\*[^*]+\*)', text.strip())
    styled = []
    for part in parts:
        if not part:
            continue
        if part.startswith("*") and part.endswith("*") and len(part) >= 2:
            inner = part[1:-1]
            if DEVANAGARI_RE.search(inner):
                styled.append(f"*{inner}*")
            else:
                styled.append(to_bold_sans(inner))
        else:
            styled.append(to_sans_italic(part))
    return f"❝{''.join(styled)}❞"

def clean_publisher_name(pub_name: str) -> str:
    """Rule 19: If publisher name contains '.', remove '.' and everything following it."""
    name = str(pub_name or "").strip()
    if "." in name:
        name = name.split(".", 1)[0].strip()
    return name

# ---------------------------------------------------------------------------
# Eligibility & Data Parsing
# ---------------------------------------------------------------------------
def is_publisher_eligible(pub):
    review_url = pub.get("review_url", "PENDING")
    download_status = pub.get("webpage_download", pub.get("webpage_extraction_successful", "PENDING"))
    classified_by = pub.get("classified_by", "PENDING")
    adjudication_status = pub.get("webpage_content_adjudication", "PENDING")

    if download_status != "SUCCESS" or review_url in ["PENDING", "NA", "", None]:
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
        return float(val_str)
    except ValueError:
        return None

def parse_critic(val):
    if val is None:
        return ""
    val_str = str(val).strip()
    if val_str.upper() in BAD_VALUES:
        return ""
    return val_str

def format_subgroup_rating(rating):
    if rating == 0:
        return "☆☆☆☆☆"
    if rating == 0.5:
        return "½"

    full = int(rating)
    half = (rating - full) >= 0.5

    stars = "★" * full
    if half:
        stars += "½"
    return stars

# ---------------------------------------------------------------------------
# Message Builder
# ---------------------------------------------------------------------------
def generate_whatsapp_message(data):
    movie = data.get("movie", {})
    movie_name = str(movie.get("name", "Unknown Movie")).strip()
    movie_slug = str(movie.get("slug", "unknown_slug")).strip()

    date_str = str(movie.get("date", "")).strip()
    year = date_str[:4] if len(date_str) >= 4 else "YYYY"

    valid_reviews = []
    rated_count = 0
    total_rating_sum = 0.0

    ai_slotted_pubs = []
    missing_highlight_pubs = []

    for pub in data.get("publishers", []):
        if not is_publisher_eligible(pub):
            continue

        raw_title = pub.get("clean_title")
        highlighted_title = pub.get("highlighted_title", pub.get("clean_highlighted_title"))
        ai_cat = str(pub.get("ai_sentiment_category", "")).strip().upper()

        pub_name = clean_publisher_name(pub.get("publisher_name", ""))

        if not raw_title or str(raw_title).strip().upper() in ["PENDING", "FAILED", ""]:
            continue

        if not highlighted_title or str(highlighted_title).strip().upper() in ["PENDING", "FAILED", ""]:
            missing_highlight_pubs.append(pub_name)
            display_title = format_headline_unicode(str(raw_title))
        else:
            display_title = format_headline_unicode(str(highlighted_title))

        # Cascading Critic Name (transliterate Devanagari -> Roman for superscript styling)
        ld_critic = parse_critic(pub.get("jsonld_critic_name"))
        ai_critic = parse_critic(pub.get("ai_critic_name"))
        final_critic = devanagari_to_roman(ld_critic if ld_critic else ai_critic)

        # Cascading Star Rating
        ld_rating = parse_rating(pub.get("jsonld_star_rating"))
        ai_rating = parse_rating(pub.get("ai_star_rating"))
        final_rating = ld_rating if ld_rating is not None else ai_rating

        if final_rating is None and ai_cat not in ["GOOD", "NEUTRAL", "BAD", "POSITIVE", "MIXED", "NEGATIVE"]:
            continue

        if final_rating is not None:
            rated_count += 1
            total_rating_sum += final_rating
            if final_rating >= 4:
                cat = "GOOD"
            elif final_rating >= 3:
                cat = "NEUTRAL"
            else:
                cat = "BAD"
        else:
            if ai_cat in ["GOOD", "POSITIVE"]:
                cat = "GOOD"
                ai_slotted_pubs.append(f"{pub_name} -> Slotted as GOOD")
            elif ai_cat in ["NEUTRAL", "MIXED"]:
                cat = "NEUTRAL"
                ai_slotted_pubs.append(f"{pub_name} -> Slotted as NEUTRAL")
            elif ai_cat in ["BAD", "NEGATIVE"]:
                cat = "BAD"
                ai_slotted_pubs.append(f"{pub_name} -> Slotted as BAD")
            else:
                continue

        valid_reviews.append({
            "title": display_title,
            "publisher": pub_name,
            "critic": final_critic,
            "rating": final_rating,
            "category": cat
        })

    total_reviews = len(valid_reviews)

    # Header Math
    avg_rating = round(total_rating_sum / rated_count, 1) if rated_count > 0 else 0.0
    if avg_rating >= 4:
        overall_verdict = "GOOD"
    elif avg_rating >= 3:
        overall_verdict = "NEUTRAL"
    else:
        overall_verdict = "BAD"

    # Rating Distribution
    dist_counts = {5: 0, 4: 0, 3: 0, 2: 0, 1: 0, 0: 0}
    for r in valid_reviews:
        if r["rating"] is not None:
            bucket = max(0, min(5, math.floor(r["rating"])))
            dist_counts[bucket] += 1

    def dist_stars(b):
        return ("★" * b) + ("☆" * (5 - b))

    dist_rows = [f"{dist_stars(b)} {format_review_count(dist_counts[b])}" for b in [5, 4, 3, 2, 1]]
    if dist_counts[0] > 0:
        dist_rows.append(f"☆☆☆☆☆ {format_review_count(dist_counts[0])}")

    # --- Message Construction ---
    lines = []

    # 1. HEADER
    lines.append(f"{to_bold_serif(movie_name.upper())} ({year})")
    lines.append("")
    lines.append(to_bold_sans("Looking at the reviews"))
    lines.append("")
    lines.append(f"{to_bold_sans(f'{avg_rating:.1f}/5')} • {to_bold_sans(overall_verdict)}")
    ratings_label = "rating" if rated_count == 1 else "ratings"
    lines.append(f"{to_sans_digits(rated_count)} {to_small_caps(ratings_label)} · {format_review_count(total_reviews)}")
    lines.append("")
    lines.append(to_small_caps("rating distribution"))
    lines.append("")
    lines.extend(dist_rows)
    lines.extend(["", ""])

    # 2. BODY CATEGORIES
    categories = {"GOOD": [], "NEUTRAL": [], "BAD": []}
    for r in valid_reviews:
        categories[r["category"]].append(r)

    cat_meta = [
        ("GOOD", "🟢", "Good"),
        ("NEUTRAL", "🟡", "Neutral"),
        ("BAD", "🔴", "Bad"),
    ]

    for cat_key, emoji, label in cat_meta:
        cat_reviews = categories[cat_key]
        cat_count = len(cat_reviews)

        lines.append(f"{emoji} {to_bold_sans(label)} · {format_review_count(cat_count)}")
        lines.append("")

        if cat_count == 0:
            lines.append("No Reviews")
            lines.extend(["", ""])
            continue

        rated_groups = {}
        unrated = []
        for r in cat_reviews:
            if r["rating"] is not None:
                rated_groups.setdefault(r["rating"], []).append(r)
            else:
                unrated.append(r)

        # Rated Subgroups (descending)
        for rating in sorted(rated_groups.keys(), reverse=True):
            group = rated_groups[rating]
            lines.append(f"{format_subgroup_rating(rating)} · {format_review_count(len(group))}")
            lines.append("")

            for idx, r in enumerate(group):
                lines.append(r["title"])
                pub_sup = to_superscript(r["publisher"])
                if r["critic"]:
                    lines.append(f"{pub_sup} · {to_superscript(r['critic'])}")
                else:
                    lines.append(pub_sup)

                if idx < len(group) - 1:
                    lines.append("")

            lines.extend(["", ""])

        # Unrated Subgroup
        if unrated:
            lines.append(f"{to_bold_sans('UNRATED')} · {format_review_count(len(unrated))}")
            lines.append("")

            for idx, r in enumerate(unrated):
                lines.append(r["title"])
                pub_sup = to_superscript(r["publisher"])
                if r["critic"]:
                    lines.append(f"{pub_sup} · {to_superscript(r['critic'])}")
                else:
                    lines.append(pub_sup)

                if idx < len(unrated) - 1:
                    lines.append("")

            lines.extend(["", ""])

    return "\n".join(lines).strip(), movie_slug, ai_slotted_pubs, missing_highlight_pubs, total_reviews

# ---------------------------------------------------------------------------
# File I/O & Entrypoint
# ---------------------------------------------------------------------------
def process_file(input_path):
    sys.stderr.write(f"\n[DEBUG] Starting processing for input file: {input_path}\n")

    try:
        with open(input_path, "r", encoding="utf-8") as f:
            json_data = json.load(f)
    except Exception as e:
        sys.stderr.write(f"[ERROR] Failed to read or parse input JSON: {str(e)}\n")
        return

    wsap_msg, slug, ai_slotted_pubs, missing_highlight_pubs, total_reviews = generate_whatsapp_message(json_data)

    try:
        out_dir = os.path.join(BASE_DIR, "data", "output", "wsap")
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, f"wsap_{slug}.txt")
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(wsap_msg)
        sys.stderr.write(f"[SUCCESS] File successfully written to: {out_path}\n")
    except Exception as e:
        sys.stderr.write(f"[FATAL ERROR] Failed to save output text file!\n")
        sys.stderr.write(f"[EXCEPTION DETAILS]: {str(e)}\n")
        traceback.print_exc(file=sys.stderr)

    try:
        log_dir = os.path.join(BASE_DIR, "logs", f"logs_{slug}")
        os.makedirs(log_dir, exist_ok=True)
        json_log_path = os.path.join(log_dir, "07-A_output-wsap.json")

        script_log_data = {}
        if os.path.exists(json_log_path) and os.path.getsize(json_log_path) > 0:
            try:
                with open(json_log_path, "r", encoding="utf-8") as lf:
                    script_log_data = json.load(lf)
            except json.JSONDecodeError:
                pass

        script_log_data[datetime.now().astimezone().isoformat()] = {
            "movie_slug": slug,
            "total_reviews_formatted": total_reviews,
            "unrated_ai_slotted_publishers": ai_slotted_pubs,
            "missing_highlight_publishers": missing_highlight_pubs
        }

        with open(json_log_path, "w", encoding="utf-8") as lf:
            json.dump(script_log_data, lf, ensure_ascii=False, indent=4)

        sys.stderr.write(f"[SUCCESS] Run metrics appended to JSON log: {json_log_path}\n")
    except Exception as e:
        sys.stderr.write(f"[ERROR] Failed to save JSON log file!\n")
        sys.stderr.write(f"[EXCEPTION DETAILS]: {str(e)}\n")

    sys.stderr.write("\n======================================================\n")
    sys.stderr.write("               FINAL EXECUTION LOGS\n")
    sys.stderr.write("======================================================\n")
    sys.stderr.write(f"\n[AI CLASSIFICATION STATUS]\n")
    sys.stderr.write(f"Successfully slotted {len(ai_slotted_pubs)} unrated reviews using 'ai_sentiment_category':\n")
    for pub in ai_slotted_pubs or ["- None"]:
        sys.stderr.write(f"  ✓ {pub}\n" if ai_slotted_pubs else f"  {pub}\n")

    sys.stderr.write(f"\n[MISSING HIGHLIGHTS STATUS]\n")
    sys.stderr.write(f"Found {len(missing_highlight_pubs)} publishers with a clean title but NO highlighted title:\n")
    if missing_highlight_pubs:
        for pub in missing_highlight_pubs:
            sys.stderr.write(f"  ⚠ {pub}\n")
    else:
        sys.stderr.write("  - None (All valid titles have highlights!)\n")
    sys.stderr.write("======================================================\n\n")

    print(wsap_msg)

def get_live_review_files():
    if not os.path.exists(LIVE_MOVIES_FILE):
        return []
    with open(LIVE_MOVIES_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    movie_list = data if isinstance(data, list) else data.get("movies", [])
    files = []
    for movie in movie_list:
        if isinstance(movie, dict) and "slug" in movie:
            path = os.path.join(REVIEWS_DIR, f"reviews_{movie['slug']}.json")
            if os.path.exists(path):
                files.append(path)
    return list(dict.fromkeys(files))

def main():
    if len(sys.argv) >= 2:
        target_files = [sys.argv[1]]
    else:
        target_files = get_live_review_files()
        if not target_files:
            sys.stderr.write("[ERROR] No input path provided and no live movies found.\n")
            sys.stderr.write("Usage: python 07-A_wsap.py [path_to_json]\n")
            sys.exit(1)

    for path in target_files:
        process_file(path)

if __name__ == "__main__":
    main()
