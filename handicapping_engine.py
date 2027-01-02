"""
Exacta AI — Core Quantitative Handicapping, Pace Map, Probability/Value,
Scratch Filter, PDF Race Slicer, and Dynamic Gemini Model Discovery Engine.

Shared by app2.py (inference & UI) and run_optimizer.py (historical replay optimizer)
so live ratings and backtest weights are 100% mathematically aligned.
"""

import ast
from datetime import datetime
from fractions import Fraction
import hashlib
import json
import math
import os
import re


# ==========================================
# 1. DYNAMIC GEMINI MODEL DISCOVERY & RANKING
# ==========================================

FALLBACK_PARSER_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
]

FALLBACK_HANDICAPPER_MODELS = [
    "gemini-4-hydrogen",
    "gemini-4-argon",
    "gemini-3.1-pro-preview",
    "gemini-3.8-flash",
    "gemini-2.5-pro",
    "gemini-2.5-flash",
]


def _model_sort_key(entry):
    """Ranks newer and more capable generateContent models toward the top."""
    mid = entry["id"].lower()
    is_gemini = 1 if mid.startswith("gemini") else 0

    # Extract primary & minor version numbers (e.g. gemini-4-..., gemini-3.8-..., gemini-2.5-...)
    m_ver = re.search(r"gemini-(\d+)(?:\.(\d+))?", mid)
    major = int(m_ver.group(1)) if m_ver else 0
    minor = int(m_ver.group(2)) if (m_ver and m_ver.group(2)) else 0

    # Tier preference within the same generation
    if "hydrogen" in mid or "ultra" in mid:
        tier = 6
    elif "pro" in mid or "argon" in mid:
        tier = 5
    elif "thinking" in mid or "reason" in mid:
        tier = 4
    elif "flash" in mid and "lite" not in mid:
        tier = 3
    elif "lite" in mid:
        tier = 2
    else:
        tier = 1

    # Penalize preview/exp/dated snapshots slightly relative to stable aliases of the same version
    is_preview = 1 if "preview" in mid else 0
    is_dated = 1 if re.search(r"-\d{2}-\d{2}|-\d{3}$|-00\d$", mid) else 0
    is_exp = 1 if ("exp" in mid or "experimental" in mid) else 0
    is_non_text = 1 if any(k in mid for k in ["tts", "image", "audio", "robotics", "computer-use", "customtools"]) else 0

    return (
        -is_gemini,
        is_non_text,
        -major,
        -minor,
        -tier,
        is_preview,
        is_exp,
        is_dated,
        mid,
    )


def fetch_available_gemini_models(api_key):
    """
    Queries the Google Generative AI API with the user's API key and returns
    ALL available models supporting generateContent, sorted cleanly.
    Returns (models_list, error_message_or_none).
    """
    if not api_key or not str(api_key).strip():
        return [], "Enter a Gemini API key to load available models."

    try:
        import google.generativeai as genai

        genai.configure(api_key=str(api_key).strip())
        discovered = []
        seen = set()
        for m in genai.list_models():
            methods = getattr(m, "supported_generation_methods", []) or []
            if "generateContent" not in methods:
                continue
            raw_name = str(getattr(m, "name", "") or "")
            clean_id = raw_name.replace("models/", "").strip()
            if not clean_id or clean_id in seen:
                continue
            seen.add(clean_id)
            discovered.append({
                "id": clean_id,
                "full_name": raw_name,
                "display_name": str(getattr(m, "display_name", clean_id) or clean_id),
                "description": str(getattr(m, "description", "") or ""),
                "input_token_limit": int(getattr(m, "input_token_limit", 0) or 0),
                "output_token_limit": int(getattr(m, "output_token_limit", 0) or 0),
            })

        discovered.sort(key=_model_sort_key)
        return discovered, None
    except Exception as exc:
        return [], str(exc)


def pick_default_parser_model(model_ids):
    """
    Ideal PDF Parser default: dynamically selects the newest standard Gemini Flash
    model available on the user's API key (fast, cheap, accurate table extraction,
    without wasting thinking tokens or losing accuracy on Flash-Lite).
    Assumes model_ids is sorted newest/best-first by _model_sort_key.
    """
    if not model_ids:
        return FALLBACK_PARSER_MODELS[0]

    excluded = ("lite", "image", "tts", "audio", "thinking", "robotics", "computer-use", "customtools", "live")

    # 1. Highest-version clean standard Gemini Flash (non-dated, non-exp preferred)
    for mid in model_ids:
        low = mid.lower()
        if (
            low.startswith("gemini")
            and "flash" in low
            and not any(x in low for x in excluded)
            and not re.search(r"-\d{2}-\d{2}|-\d{3}$|-00\d$", low)
            and "exp" not in low
        ):
            return mid

    # 2. Any standard Gemini Flash (including dated/exp)
    for mid in model_ids:
        low = mid.lower()
        if low.startswith("gemini") and "flash" in low and not any(x in low for x in excluded):
            return mid

    # 3. Fallback to any Gemini Flash (including lite)
    for mid in model_ids:
        low = mid.lower()
        if low.startswith("gemini") and "flash" in low and not any(
            x in low for x in ("image", "tts", "audio", "robotics", "computer-use")
        ):
            return mid

    return model_ids[0]


def pick_default_handicapper_model(model_ids):
    """
    Ideal Handicapping Model default: dynamically selects the newest/strongest
    flagship, Pro, Hydrogen, Argon, or Reasoning Gemini model available on the
    user's API key for deep Stage 2 handicapping.
    Assumes model_ids is sorted newest/best-first by _model_sort_key.
    """
    if not model_ids:
        return FALLBACK_HANDICAPPER_MODELS[0]

    excluded = ("image", "tts", "audio", "vision", "lite", "robotics", "computer-use", "customtools", "live")
    flagship_tokens = ("hydrogen", "ultra", "pro", "argon", "thinking")

    # 1. Highest-version clean flagship / Pro / Hydrogen / Argon model (non-dated, non-exp)
    for mid in model_ids:
        low = mid.lower()
        if (
            low.startswith("gemini")
            and any(k in low for k in flagship_tokens)
            and not any(x in low for x in excluded)
            and not re.search(r"-\d{2}-\d{2}|-\d{3}$|-00\d$", low)
            and "exp" not in low
        ):
            return mid

    # 2. Any flagship / Pro / Hydrogen / Argon model (including dated/exp)
    for mid in model_ids:
        low = mid.lower()
        if low.startswith("gemini") and any(k in low for k in flagship_tokens) and not any(x in low for x in excluded):
            return mid

    # 3. Fallback to newest standard Flash
    return pick_default_parser_model(model_ids)


def format_model_label(model_id, models_by_id):
    """Formats a concise, informative label for Streamlit model dropdowns."""
    meta = models_by_id.get(model_id)
    if not meta:
        return model_id
    disp = meta.get("display_name", "")
    in_lim = meta.get("input_token_limit", 0)
    out_lim = meta.get("output_token_limit", 0)
    ctx_str = f"{in_lim // 1000}k" if in_lim >= 1000 else ""
    out_str = f"{out_lim // 1000}k out" if out_lim >= 1000 else ""
    specs = " / ".join(filter(None, [ctx_str, out_str]))
    if disp and disp.lower() != model_id.lower():
        return f"{model_id} — {disp}" + (f" ({specs})" if specs else "")
    return f"{model_id}" + (f" ({specs})" if specs else "")


def recommended_max_output_tokens(model_id, models_by_id):
    """
    Returns an output token ceiling safe for thinking/reasoning models so
    JSON responses are never truncated mid-object.
    """
    meta = models_by_id.get(model_id, {})
    limit = int(meta.get("output_token_limit", 0) or 0)
    # Thinking tokens count toward this ceiling, and a full field needs a long reply
    if limit >= 32768:
        return 32768
    if limit >= 16384:
        return 16384
    if limit >= 4096:
        return limit
    return 8192


def normalize_model_name(name, available_ids=None):
    """
    Strips 'models/' prefix cleanly without hijacking a model the user
    explicitly selected from their API key's available list.
    """
    clean = str(name or "").strip()
    if clean.startswith("models/"):
        clean = clean.replace("models/", "", 1)

    if available_ids and clean in available_ids:
        return clean

    shorthands = {
        "3.8-flash": "gemini-3.8-flash",
        "4-hydrogen": "gemini-4-hydrogen",
        "hydrogen": "gemini-4-hydrogen",
    }
    return shorthands.get(clean, clean)


def build_fallback_model_chain(primary_model, parser_model, available_ids=None):
    """
    Constructs an ordered deduplicated retry chain anchored to models actually
    available on the user's API key (avoiding hardcoded unavailable model names).
    """
    candidates = [primary_model, parser_model]
    if available_ids:
        for pref in [
            pick_default_handicapper_model(available_ids),
            pick_default_parser_model(available_ids),
        ]:
            candidates.append(pref)
    else:
        candidates.extend(["gemini-3.8-flash", "gemini-2.5-flash"])

    seen = set()
    ordered = []
    for m in candidates:
        cm = normalize_model_name(m, available_ids)
        if cm and cm not in seen:
            seen.add(cm)
            ordered.append(cm)
    return ordered


# ==========================================
# 2. TRACK WEIGHTS & NORMALIZATION
# ==========================================

DEFAULT_PILLAR_WEIGHTS = {
    "speed": 0.26,
    "class": 0.20,
    "pace": 0.18,
    "form": 0.15,
    "surface_dist": 0.12,
    "connections": 0.09,
}

DEFAULT_TRACK_WEIGHTS = {
    "lone_speed_bonus": 3.5,
    "trouble_trip_bonus": 2.5,
    "sprint_route_bonus": -1.5,
    "bounce_penalty": -2.5,
    "pillar_weights": dict(DEFAULT_PILLAR_WEIGHTS),
}


def normalize_track_key(track_name):
    """Canonical track key so 'Del_Mar' and 'Del Mar' always match."""
    return re.sub(r"[\s_\-]+", " ", str(track_name or "").strip().lower()).strip()


def load_weights_for_track(track_name, weights_path):
    """
    Loads optimized track weights cleanly, unwrapping nested {'weights': {...}}
    blocks and matching both underscore and space track names.
    """
    resolved = dict(DEFAULT_TRACK_WEIGHTS)
    resolved["pillar_weights"] = dict(DEFAULT_PILLAR_WEIGHTS)

    if not weights_path or not os.path.exists(weights_path):
        return resolved

    try:
        with open(weights_path, "r", encoding="utf-8") as f:
            all_weights = json.load(f)
    except Exception:
        return resolved

    target_key = normalize_track_key(track_name)
    matched_entry = None
    for stored_track, entry in all_weights.items():
        if normalize_track_key(stored_track) == target_key:
            matched_entry = entry
            break

    if not isinstance(matched_entry, dict):
        return resolved

    raw_w = matched_entry.get("weights", matched_entry)
    if isinstance(raw_w, dict):
        for k in ["lone_speed_bonus", "trouble_trip_bonus", "sprint_route_bonus", "bounce_penalty"]:
            if k in raw_w and raw_w[k] is not None:
                try:
                    # Clamp to safe anti-overfit bounds
                    val = float(raw_w[k])
                    if k == "lone_speed_bonus":
                        val = max(0.0, min(6.0, val))
                    elif k == "trouble_trip_bonus":
                        val = max(0.0, min(5.0, val))
                    elif k == "sprint_route_bonus":
                        val = max(-4.0, min(3.0, val))
                    elif k == "bounce_penalty":
                        val = max(-5.0, min(0.0, val))
                    resolved[k] = round(val, 2)
                except Exception:
                    pass

        if isinstance(raw_w.get("pillar_weights"), dict):
            pw = {}
            for pk, default_v in DEFAULT_PILLAR_WEIGHTS.items():
                try:
                    pw[pk] = max(0.03, float(raw_w["pillar_weights"].get(pk, default_v)))
                except Exception:
                    pw[pk] = default_v
            total = sum(pw.values())
            if total > 0:
                resolved["pillar_weights"] = {k: round(v / total, 4) for k, v in pw.items()}

    return resolved


# ==========================================
# 3. DETERMINISTIC SCRATCH PARSER & FILTER
# ==========================================

_CHANGE_WORDS = re.compile(
    r"\b(?:changed? to|weight carried|overweight|jockey|rider|blinkers|equipment|medication|gear|first[\- ]time)\b", re.IGNORECASE
)
_SCRATCH_WORDS = re.compile(r"\b(?:scr|scratch|scratched|scratching|late scratching|non[\-\s]?runner)\b", re.IGNORECASE)
# "#2   Rollofthesoul   Scratched - Veterinarian   1:30 PM ET", copied from Equibase's changes page
_PASTED_SCRATCH_RE = re.compile(r"^#\s*(\d{1,2}[A-Za-z]?)\s+(.+?)\s+Scratched\b", re.IGNORECASE)


def parse_scratches_text(scratches_text):
    """
    Parses user-entered scratches into race-indexed program numbers and horse names.
    Supports formats like:
      'R1: 2, 5' | 'Race 3 - #4, #7' | 'R4 #6 Credit Risk' | 'Scratch #9'
    and Equibase's changes page pasted whole. Weight, rider and gear changes are not scratches.
    Does NOT misread track condition notes like 'Rail out 6m' or 'Heavy 8'.
    """
    by_race_nums = {}   # int race_num -> set of program number strings
    by_race_names = {}  # int race_num -> set of lowercase horse names
    global_names = set()

    if not scratches_text or not scratches_text.strip():
        return {"by_race_nums": by_race_nums, "by_race_names": by_race_names, "global_names": global_names}

    # Split on newlines, semicolons, and "|" before another race ("R1: 2, 5 | R3: #4")
    lines = re.split(r"[\r\n;]+|\|(?=\s*(?:race|r)\s*[:#]?\s*\d)", scratches_text, flags=re.IGNORECASE)
    current_race = None

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue

        # Ignore pure track/surface change directives with no horse scratches
        low = line.lower()
        if any(p in low for p in ["off the turf", "off turf", "off-turf", "moved to dirt", "rail out", "going:", "track condition"]):
            # Still allow if the line explicitly starts with a race scratch list like "R2 scr: 3, 5"
            if not re.search(r"\b(?:scr|scratch|out|nr)\b", low):
                continue

        # Heading on Equibase's changes page: "Race: 2   Changes   Time Posted"
        page_heading = re.match(r"^race:\s*(\d{1,2})\b(?:\s+changes\b.*)?$", line, re.IGNORECASE)
        if page_heading:
            current_race = int(page_heading.group(1))
            continue
        pasted = _PASTED_SCRATCH_RE.match(line)
        if pasted and current_race is not None:
            by_race_nums.setdefault(current_race, set()).add(pasted.group(1).upper())
            by_race_names.setdefault(current_race, set()).add(re.sub(r"\s+", " ", pasted.group(2)).strip().lower())
            continue
        if low.startswith("scratch reason") or (_CHANGE_WORDS.search(line) and not _SCRATCH_WORDS.search(line)):
            continue
        line = re.sub(r"\b\d{1,2}[:.]\d{2}\s*(?:am|pm)\b(?:\s*[A-Z]{2,4}\b)?", " ", line, flags=re.IGNORECASE).strip()

        # Detect race header(s) on this line: "R1:", "Race 2 -", "Race #3:"
        race_match = re.match(r"^(?:race\s*:?\s*#?|r)\s*(\d{1,2})\b\s*[:\-\.]?\s*(.*)$", line, re.IGNORECASE)
        if race_match:
            current_race = int(race_match.group(1))
            rest = race_match.group(2).strip()
        else:
            # A standalone "Scr: Horse Name" line with no race prefix applies card-wide
            if re.match(r"^(?:scr|scratch|scratched|non[\-\s]?runner|nr)\b\s*[:\-]", line, re.IGNORECASE):
                current_race = None
            rest = line

        if not rest:
            continue

        # Extract program numbers when race is scoped OR explicit '#' / 'scr' marker is present
        has_explicit_scratch_cue = (
            race_match is not None
            or "#" in rest
            or re.search(r"\b(?:scr|scratch|scratched|out|nr|non[\-\s]?runner)\b", rest, re.IGNORECASE) is not None
        )

        if current_race is not None and has_explicit_scratch_cue:
            # Strip trailing distance/condition measurements so '6f' or '1200m' aren't read as program #s
            cleaned_for_nums = re.sub(r"\b\d+(?:\.\d+)?\s*(?:f|m|mi|mile|kg|lb|st|yrs?|yo)\b", " ", rest, flags=re.IGNORECASE)
            nums = re.findall(r"(?:#|\b)(\d{1,2}[A-Za-z]?)\b", cleaned_for_nums)
            if nums:
                by_race_nums.setdefault(current_race, set()).update(n.upper() for n in nums)

            # Extract any horse names separated by commas (2+ alphabetic words or single word >= 4 chars not a keyword)
            ignore_words = {"scr", "scratch", "scratched", "out", "off", "turf", "dirt", "none", "all", "race", "races", "nr", "non", "runner"}
            for seg in re.split(r"[,/]+", rest):
                name_cand = re.sub(r"#?\d+[A-Za-z]?", "", seg).strip(" -:.()")
                words = [w for w in re.findall(r"[A-Za-z']+", name_cand) if w.lower() not in ignore_words]
                if len(words) >= 2 or (len(words) == 1 and len(words[0]) >= 5):
                    by_race_names.setdefault(current_race, set()).add(" ".join(words).lower())
        elif re.search(r"\b(?:scr|scratch|scratched|non[\-\s]?runner)\b", rest, re.IGNORECASE):
            # Global horse-name scratch (no race number given)
            cleaned = re.sub(r"\b(?:scr|scratch|scratched|non[\-\s]?runner|nr)\b[:\-]?", "", rest, flags=re.IGNORECASE)
            for seg in re.split(r"[,]+", cleaned):
                name_cand = re.sub(r"#?\d+[A-Za-z]?", "", seg).strip(" -:.()")
                if len(name_cand) >= 4 and re.search(r"[A-Za-z]{3,}", name_cand):
                    global_names.add(name_cand.lower())

    return {
        "by_race_nums": by_race_nums,
        "by_race_names": by_race_names,
        "global_names": global_names,
    }


def describe_scratches(parsed_scratches):
    """One line saying which scratches were understood, or "" when there were none."""
    nums = parsed_scratches.get("by_race_nums", {})
    names = parsed_scratches.get("by_race_names", {})
    parts = []
    for race in sorted(set(nums) | set(names)):
        ordered = sorted(nums.get(race, set()), key=lambda n: (int(re.match(r"\d+", n).group()), n))
        who = ", ".join(f"#{n}" for n in ordered) or ", ".join(sorted(names[race]))
        parts.append(f"R{race}: {who}")
    if parsed_scratches.get("global_names"):
        parts.append("any race: " + ", ".join(sorted(parsed_scratches["global_names"])))
    return " · ".join(parts)


def filter_scratched_contenders(contenders, race_num, parsed_scratches):
    """
    Deterministically removes any scratched contenders for race_num before
    pace mapping, scoring, or wager generation.
    """
    if not contenders or not parsed_scratches:
        return contenders, []

    try:
        r_int = int(re.sub(r"[^\d]", "", str(race_num)) or 0)
    except Exception:
        r_int = 0

    scr_nums = parsed_scratches.get("by_race_nums", {}).get(r_int, set())
    scr_names = parsed_scratches.get("by_race_names", {}).get(r_int, set()) | parsed_scratches.get("global_names", set())

    if not scr_nums and not scr_names:
        return contenders, []

    kept = []
    removed = []
    for h in contenders:
        pnum = str(h.get("program_number", h.get("number", ""))).strip().lstrip("#").upper()
        hname = str(h.get("horse_name", h.get("name", ""))).strip().lower()
        # Strip country suffixes like "(NZ)", "(IRE)", "(GB)" for matching
        hname_base = re.sub(r"\s*\([a-z]{2,4}\)\s*$", "", hname).strip()

        is_scr = False
        if pnum and (pnum in scr_nums or _number_key(pnum) in {_number_key(n) for n in scr_nums}):
            is_scr = True
        elif hname_base and any(sn == hname_base or sn == hname for sn in scr_names):
            is_scr = True

        if is_scr:
            removed.append(f"#{pnum} {h.get('horse_name', h.get('name', ''))}".strip())
        else:
            kept.append(h)

    return kept, removed


# ==========================================
# 4. ODDS, PROBABILITY & VALUE ENGINE
# ==========================================

def parse_odds_to_decimal(odds_val):
    """
    Converts US fractional ('5-2', '9/5', 'EVEN'), UK ('11/4'), or AUS/Decimal
    ('$4.50', '4.5') morning line odds to decimal odds (> 1.0).
    Returns None if unavailable or invalid.
    """
    if odds_val is None:
        return None
    s = str(odds_val).strip().upper()
    if not s or s in {"N/A", "NONE", "NULL", "TBD", "-", "SCR", "UNK"}:
        return None

    if s in {"EVEN", "EVENS", "EVN", "EVS", "1-1", "1/1"}:
        return 2.0

    # Strip currency symbols & spaces around separators
    has_dollar = "$" in s or "£" in s or "€" in s
    s_clean = s.replace("$", "").replace("£", "").replace("€", "").replace(",", "").strip()

    # Fractional: '5-2', '9/5', '10-1'
    m_frac = re.match(r"^(\d+(?:\.\d+)?)\s*(?:[-/:]|TO)\s*(\d+(?:\.\d+)?)$", s_clean)
    if m_frac:
        num = float(m_frac.group(1))
        den = float(m_frac.group(2))
        if den > 0 and num > 0:
            return round((num / den) + 1.0, 2)
        return None

    # Decimal or bare numeric
    m_num = re.match(r"^(\d+(?:\.\d+)?)$", s_clean)
    if m_num:
        val = float(m_num.group(1))
        if val <= 1.0:
            return None
        # Bare currency/decimal like '$4.50' or '3.2' is already decimal odds
        if has_dollar or "." in s_clean:
            return round(val, 2)
        # Bare integer like '6' could be decimal 6.0 or US 6-1; treat as decimal if <= 100
        return round(val, 2)

    return None


def decimal_to_fair_odds_str(dec_odds):
    """Formats decimal fair odds into readable US fractional + decimal format."""
    if not dec_odds or dec_odds <= 1.01:
        return "1-9 ($1.10)"

    profit = dec_odds - 1.0
    if 0.95 <= profit <= 1.08:
        return f"EVEN (${dec_odds:.2f})"

    # Snap to familiar racing odds ladder for clean readability
    common_ladder = [
        (0.20, "1-5"), (0.40, "2-5"), (0.50, "1-2"), (0.60, "3-5"),
        (0.80, "4-5"), (1.00, "EVEN"), (1.20, "6-5"), (1.40, "7-5"),
        (1.50, "3-2"), (1.80, "9-5"), (2.00, "2-1"), (2.50, "5-2"),
        (3.00, "3-1"), (3.50, "7-2"), (4.00, "4-1"), (4.50, "9-2"),
        (5.00, "5-1"), (6.00, "6-1"), (7.00, "7-1"), (8.00, "8-1"),
        (9.00, "9-1"), (10.0, "10-1"), (12.0, "12-1"), (15.0, "15-1"),
        (20.0, "20-1"), (30.0, "30-1"), (50.0, "50-1"),
    ]
    closest_label = min(common_ladder, key=lambda item: abs(item[0] - profit))[1]
    if profit > 55.0:
        closest_label = f"{int(round(profit))}-1"
    return f"{closest_label} (${dec_odds:.2f})"


def compute_field_probabilities_and_value(scored_contenders, tau=5.5):
    """
    Converts final field ratings into calibrated Softmax win probabilities,
    fair odds, value edges (EV %), and detects False Favorites. Value is judged on
    current odds once any have been entered, otherwise on the morning line.
    Mutates & returns (scored_contenders, race_value_summary).
    """
    if not scored_contenders:
        return scored_contenders, {}

    max_r = max(float(c.get("rating", 75.0)) for c in scored_contenders)
    exps = [math.exp((float(c.get("rating", 75.0)) - max_r) / tau) for c in scored_contenders]
    sum_exp = sum(exps) or 1.0

    # Once current odds are in, a horse without them gets no value: the two prices don't mix
    price_key = "live_odds" if any(c.get("live_odds") for c in scored_contenders) else "ml_odds"
    price_label = "Now" if price_key == "live_odds" else "ML"

    # Gather parsed implied probabilities for takeout-adjusted comparison
    raw_ml_probs = []
    for c in scored_contenders:
        ml_dec = parse_odds_to_decimal(c.get(price_key))
        c["ml_decimal"] = ml_dec
        raw_ml_probs.append((1.0 / ml_dec) if ml_dec else 0.0)

    valid_ml_count = sum(1 for p in raw_ml_probs if p > 0)
    ml_overround = sum(raw_ml_probs) if valid_ml_count >= 2 else 0.0

    best_overlay = None
    false_favorite = None
    shortest_ml_horse = None
    shortest_ml_dec = 999.0

    for idx, (c, ex) in enumerate(zip(scored_contenders, exps)):
        prob = ex / sum_exp
        fair_dec = round(1.0 / prob, 2) if prob > 0.005 else 99.0
        c["win_prob"] = round(prob * 100.0, 1)
        c["fair_decimal"] = fair_dec
        c["fair_odds"] = decimal_to_fair_odds_str(fair_dec)

        ml_dec = c.get("ml_decimal")
        if ml_dec:
            # Expected return % on a $1 win bet at ML odds
            ev_pct = round(((prob * ml_dec) - 1.0) * 100.0, 1)
            c["value_edge_pct"] = ev_pct

            if ml_overround > 0.85:
                c["ml_fair_prob"] = round(((1.0 / ml_dec) / ml_overround) * 100.0, 1)

            if ev_pct >= 15.0 and prob >= 0.10:
                c["value_tag"] = f"💎 +{ev_pct:.0f}% OVERLAY"
                if best_overlay is None or (ev_pct > best_overlay.get("value_edge_pct", -999) and prob >= 0.12):
                    best_overlay = c
            elif ev_pct <= -20.0 and ml_dec <= 3.6:
                c["value_tag"] = f"⚠️ {ev_pct:.0f}% UNDERLAY"
            else:
                c["value_tag"] = "Fair Price"

            if ml_dec < shortest_ml_dec:
                shortest_ml_dec = ml_dec
                shortest_ml_horse = (idx, c)
        else:
            c["value_edge_pct"] = None
            c["value_tag"] = ""

    # False Favorite Detection: heavy ML favorite (<= 2.2-1 / $3.20) ranked #3+ OR big rating deficit / bounce risk
    top_rating = float(scored_contenders[0].get("rating", 80.0))
    if shortest_ml_horse is not None:
        fav_idx, fav = shortest_ml_horse
        fav_gap_behind = top_rating - float(fav.get("rating", 80.0))
        fav_ev = fav.get("value_edge_pct")
        fav_bounce = bool(fav.get("bounce_risk", False))
        if shortest_ml_dec <= 3.2 and (
            fav_idx >= 2
            or fav_gap_behind >= 4.0
            or (fav_idx >= 1 and fav_bounce and (fav_ev is not None and fav_ev <= -20.0))
        ):
            false_favorite = {
                "number": fav.get("number", ""),
                "name": fav.get("name", ""),
                "ml_odds": fav.get(price_key, ""),
                "rank": fav_idx + 1,
                "model_prob": fav.get("win_prob", 0.0),
                "fair_odds": fav.get("fair_odds", ""),
                "reason": (
                    f"{'Current' if price_label == 'Now' else 'ML'} Favorite #{fav.get('number')} {fav.get('name')} ({fav.get(price_key)}) ranks #{fav_idx + 1} "
                    f"in model ({fav.get('win_prob', 0):.0f}% fair win prob, Fair {fav.get('fair_odds')})"
                    + (" + Bounce Risk!" if fav_bounce else ".")
                ),
            }

    summary = {
        "best_overlay": best_overlay,
        "false_favorite": false_favorite,
        "has_ml_odds": valid_ml_count >= 2,
        "price_label": price_label,
    }
    return scored_contenders, summary


# ==========================================
# 5. CANONICAL RUNNING STYLE & POST-SCRATCH PACE MAP
# ==========================================

def normalize_running_style(raw_style):
    """Maps any running style label into canonical E / P / S / C."""
    s = str(raw_style or "").strip().upper()
    if s in {"E", "P", "S", "C"}:
        return s
    if any(k in s for k in ["E/P", "PRESS", "STALK", "PROMINENT", "ON-PACE", "ON PACE", "BOX", "HANDY", "TRACK"]):
        return "P"
    if any(k in s for k in ["LEAD", "FRONT", "EARLY", "PACE", "SPEED", "WIRE", "GATE"]):
        return "E"
    if any(k in s for k in ["SWOOP", "MID", "OFF-PACE", "OFF PACE", "SUSTAIN"]):
        return "S"
    if any(k in s for k in ["CLOS", "REAR", "BACK", "DEEP", "LATE", "TRAIL"]):
        return "C"
    return "P"


def is_sprint_distance(race_dist):
    """Determines whether a race distance string represents a sprint (<= 7f / <= 1350m)."""
    d = str(race_dist or "").lower()
    # Metric check (e.g., 1000m, 1200m, 1300m vs 1400m+)
    m_met = re.search(r"(\d{3,4})\s*m\b", d)
    if m_met:
        return int(m_met.group(1)) <= 1350
    # Furlongs check (e.g., 5f, 5.5f, 6 1/2 furlongs, 7f)
    if "mile" in d or re.search(r"\b1\s*m\b", d) or re.search(r"\b1\s+\d/\d", d):
        return False
    m_furl = re.search(r"(\d+(?:\.\d+)?)\s*(?:f|furlong)", d)
    if m_furl:
        return float(m_furl.group(1)) <= 7.0
    if any(k in d for k in ["sprint", "5 1/2", "6 1/2", "5.5", "6.5"]):
        return True
    return False


def analyze_race_pace_map(active_contenders, race_dist="", race_surf=""):
    """
    Deterministically computes the post-scratch pace shape from active contenders.
    Eliminates LLM pace hallucinations and ensures Lone Speed / Meltdown accuracy.
    """
    counts = {"E": 0, "P": 0, "S": 0, "C": 0}
    e_runners = []
    p_runners = []

    for h in active_contenders:
        feats = h.get("features", {}) if isinstance(h.get("features"), dict) else {}
        style = normalize_running_style(feats.get("running_style", ""))
        counts[style] += 1
        pnum = str(h.get("program_number", h.get("number", ""))).strip()
        hname = str(h.get("horse_name", h.get("name", ""))).strip()
        esp = 0
        try:
            esp = float(feats.get("early_speed_pts", 0) or 0)
        except Exception:
            esp = 0
        if style == "E":
            e_runners.append((pnum, hname, esp))
        elif style == "P":
            p_runners.append((pnum, hname, esp))

    sprint = is_sprint_distance(race_dist)
    num_e = counts["E"]
    num_p = counts["P"]
    meltdown_threshold = 3 if sprint else 4

    lone_speed_num = None
    if num_e == 1:
        scenario = "Lone Speed"
        lone_speed_num = e_runners[0][0]
        summary = f"🔥 Lone Speed (#{e_runners[0][0]} {e_runners[0][1]}) — Uncontested Front-Runner"
    elif num_e == 0:
        scenario = "Paceless / Soft Pace"
        summary = f"🐢 Soft/Paceless ({num_p} P, {counts['S']} S, {counts['C']} C) — Favors Tactical Pressers"
    elif num_e >= meltdown_threshold or (sprint and num_e == 2 and num_p >= 4):
        scenario = "Pace Meltdown"
        e_list = ", ".join(f"#{x[0]}" for x in e_runners[:4])
        summary = f"💥 Speed Duel / Meltdown ({num_e} E's: {e_list}) — Favors Stalkers & Swoopers"
    else:
        scenario = "Honest Pace"
        summary = f"⚖️ Honest Pace ({num_e} E, {num_p} P, {counts['S']} S, {counts['C']} C)"

    return {
        "scenario": scenario,
        "summary": summary,
        "counts": counts,
        "lone_speed_num": lone_speed_num,
        "is_sprint": sprint,
        "e_count": num_e,
    }


# ==========================================
# 6. DECOMPOSED 6-PILLAR COMPOSITE RATING ENGINE
# ==========================================

TROUBLE_KEYWORDS_A = [
    "blocked", "boxed in", "no room", "checked sharply", "steadied hard",
    "clipped heels", "stumbled badly", "squeezed at start", "shut off",
    "held up", "never saw daylight", "checked at", "veered",
]
TROUBLE_KEYWORDS_B = [
    "wide throughout", "4-wide", "5-wide", "3-wide no cover", "bumped start",
    "slowly away", "dwelt", "began awkwardly", "raced keenly", "covered ground",
    "parked out", "overland",
]


def _extract_trouble_grade(features):
    """Detects Grade A / Grade B trouble trip from structured grade OR descriptive notes."""
    grade = str(features.get("trouble_trip_grade", features.get("trouble_trip", ""))).strip()
    low = grade.lower()
    if not low or low in {"none", "n/a", "null", "clean"}:
        # Also check separate trouble_trip_note if present
        note = str(features.get("trouble_trip_note", "")).strip().lower()
        if not note or note in {"none", "n/a"}:
            return "None"
        low = note

    if "grade a" in low or low == "a":
        return "Grade A"
    if "grade b" in low or low == "b":
        return "Grade B"
    if any(k in low for k in TROUBLE_KEYWORDS_A):
        return "Grade A"
    if any(k in low for k in TROUBLE_KEYWORDS_B):
        return "Grade B"
    return "None"


def calculate_composite_rating(
    features,
    track_name="",
    track_weights=None,
    pace_map=None,
    program_num="",
    barrier_num="",
    race_surf="",
    race_dist="",
    field_size=0,
    track_cond="",
    is_off_turf=False,
    live_bias="None / Neutral",
    track_profile=None,
):
    """
    Computes a transparent, calibrated, anti-double-counting horse rating (55-99).
    Blends the 6 decomposed quantitative pillars (75%) with ai_holistic_score (25%),
    then applies deterministic post-scratch pace map, trip, bounce, track geometry,
    wet/OTT, and live card bias adjustments ONCE.
    """
    weights = track_weights or DEFAULT_TRACK_WEIGHTS
    pw = weights.get("pillar_weights", DEFAULT_PILLAR_WEIGHTS)
    breakdown = {}

    try:
        holistic = float(features.get("ai_holistic_score", 80.0))
    except Exception:
        holistic = 80.0

    # Check for 6-pillar component scores
    pillar_keys = {
        "speed": "speed_score",
        "class": "class_score",
        "pace": "pace_fit_score",
        "form": "form_cycle_score",
        "surface_dist": "surface_distance_score",
        "connections": "connections_score",
    }
    valid_pillars = {}
    for k, fk in pillar_keys.items():
        raw_v = features.get(fk)
        if raw_v is not None and raw_v != "":
            try:
                fv = float(raw_v)
                if 20.0 <= fv <= 100.0:
                    valid_pillars[k] = fv
            except Exception:
                pass

    has_decomposed = len(valid_pillars) >= 4
    if has_decomposed:
        w_sum = sum(pw.get(k, DEFAULT_PILLAR_WEIGHTS[k]) for k in valid_pillars)
        pillar_avg = sum(
            valid_pillars[k] * pw.get(k, DEFAULT_PILLAR_WEIGHTS[k])
            for k in valid_pillars
        ) / (w_sum or 1.0)
        base_score = (0.75 * pillar_avg) + (0.25 * holistic)
        breakdown["pillar_avg"] = round(pillar_avg, 1)
    else:
        base_score = holistic

    score = base_score
    breakdown["base"] = round(base_score, 1)

    style = normalize_running_style(features.get("running_style", ""))
    pnum_clean = str(program_num or "").strip().lstrip("#")
    bar_digits = re.sub(r"[^\d]", "", str(barrier_num or ""))
    bar_int = int(bar_digits) if bar_digits.isdigit() else 0
    sprint = is_sprint_distance(race_dist)
    surf_low = str(race_surf or "").lower()
    dist_low = str(race_dist or "").lower()
    cond_low = str(track_cond or "").lower()
    track_clean = normalize_track_key(track_name)
    harness = is_harness_race(race_dist, race_surf, track_profile)

    # --- A. DETERMINISTIC POST-SCRATCH PACE MAP ADJUSTMENT (No Double Counting) ---
    pace_delta = 0.0
    lone_bonus = float(weights.get("lone_speed_bonus", 3.5))
    # When decomposed scores are present, pace_fit_score already captures partial pace fit; scale cleanly
    pace_scale = 0.70 if has_decomposed else 1.0

    if pace_map:
        scen = pace_map.get("scenario", "Honest Pace")
        if scen == "Lone Speed" and pnum_clean and pnum_clean == str(pace_map.get("lone_speed_num", "")):
            # Avoid double-counting if holistic already jumped to 94+ purely on lone speed
            pace_delta += lone_bonus * pace_scale
        elif scen == "Paceless / Soft Pace":
            if style == "P":
                pace_delta += 1.2 * pace_scale
            elif style == "C":
                pace_delta -= 1.8 * pace_scale
        elif scen == "Pace Meltdown":
            if style == "E":
                pace_delta -= (2.8 if bar_int >= 6 else 1.8) * pace_scale
            elif style == "S":
                pace_delta += 2.2 * pace_scale
            elif style == "C":
                pace_delta += 1.8 * pace_scale
            elif style == "P":
                pace_delta += 0.8 * pace_scale
    else:
        # Legacy fallback when called without full-field pace_map
        if str(features.get("is_lone_speed", "")).strip().lower() == "true":
            pace_delta += lone_bonus * pace_scale

    if abs(pace_delta) >= 0.1:
        score += pace_delta
        breakdown["pace_map"] = round(pace_delta, 1)

    # --- B. TROUBLE TRIP UPGRADE ---
    trip_grade = _extract_trouble_grade(features)
    tt_bonus = float(weights.get("trouble_trip_bonus", 2.5))
    trip_delta = 0.0
    if trip_grade == "Grade A":
        trip_delta = tt_bonus * (0.75 if has_decomposed else 1.0)
    elif trip_grade == "Grade B":
        trip_delta = (tt_bonus * 0.45) * (0.75 if has_decomposed else 1.0)
    if trip_delta:
        score += trip_delta
        breakdown["trouble_trip"] = round(trip_delta, 1)

    # --- C. DISTANCE TRANSITION ---
    dist_trans = str(features.get("distance_transition", "")).strip().lower()
    sr_weight = float(weights.get("sprint_route_bonus", -1.5))
    if any(k in dist_trans for k in ["stretch", "sprint to route", "sprint-to-route"]):
        # Only penalize stretch-out if surface/distance score isn't already elite
        if valid_pillars.get("surface_dist", 75.0) < 86.0:
            score += sr_weight
            breakdown["dist_trans"] = round(sr_weight, 1)
    elif any(k in dist_trans for k in ["cutback", "route to sprint", "route-to-sprint"]):
        if valid_pillars.get("pace", 80.0) >= 82.0:
            score += 0.8
            breakdown["dist_trans"] = 0.8

    # --- D. BOUNCE RISK PENALTY (Peak-effort regression filter) ---
    bounce_flag = str(features.get("bounce_risk", "")).strip().lower() == "true"
    risk_flag_str = str(features.get("key_risk_flag", "")).strip().lower()
    if bounce_flag or "bounce" in risk_flag_str:
        b_pen = float(weights.get("bounce_penalty", -2.5))
        score += b_pen
        breakdown["bounce_risk"] = round(b_pen, 1)

    # --- E. SURFACE & DISTANCE-AWARE TRACK GEOMETRY (Fixes Saratoga/Goodwood Bugs!) ---
    geo_delta = 0.0

    # Del Mar: Durante 1M / 1 1/16M turf route outer-post cliff; inside speed edge
    if "del mar" in track_clean:
        if "turf" in surf_low and not sprint:
            if bar_int >= 8 and not (pace_map and pace_map.get("lone_speed_num") == pnum_clean):
                geo_delta -= 3.5
            elif 1 <= bar_int <= 3:
                geo_delta += 2.0
        elif sprint:
            if 1 <= bar_int <= 3 and style in {"E", "P"}:
                geo_delta += 1.5
            elif bar_int >= 9 and style == "C":
                geo_delta -= 1.5

    # Saratoga: Strictly respects tracks/saratoga.json!
    # Outer posts hurt ONLY on Inner Turf routes & 1 1/8M dirt routes — NOT 5.5F Mellon turf or 6F/7F dirt sprints!
    elif "saratoga" in track_clean and "harness" not in track_clean:
        is_inner_turf_route = ("turf" in surf_low and not sprint) or ("inner" in dist_low)
        is_9f_dirt = ("dirt" in surf_low and any(k in dist_low for k in ["1 1/8", "9f", "1 1/4"]))
        if is_inner_turf_route or is_9f_dirt:
            if bar_int >= 8:
                geo_delta -= 3.0
            elif 1 <= bar_int <= 4:
                geo_delta += 1.5

    # Goodwood: Style-differentiated traffic/camber adjustments (NOT a flat constant on all horses!)
    elif "goodwood" in track_clean:
        if field_size >= 14:
            if style == "C":
                geo_delta -= 2.5
            elif style == "P":
                geo_delta += 1.5
        if sprint and 1 <= bar_int <= 5:
            geo_delta += 1.2

    # Wolverhampton Tapeta: sharp turns & short straight
    elif "wolverhampton" in track_clean or "wolv" in track_clean:
        if bar_int >= 8:
            geo_delta -= 2.5
        elif 1 <= bar_int <= 4:
            geo_delta += 2.0
        if style in {"E", "P"}:
            geo_delta += 2.0
        elif style == "C":
            geo_delta -= 2.0

    # Harness: measured win rates by post, where the track profile has them
    if harness:
        gait = "trot" if "trot" in f"{dist_low} {surf_low}" else "pace" if "pace" in f"{dist_low} {surf_low}" else ""
        post_delta = harness_post_adjustment(bar_int, gait, track_profile)
        if abs(post_delta) >= 0.1:
            score += post_delta
            breakdown["harness_post"] = round(post_delta, 1)

    if abs(geo_delta) >= 0.1:
        # Scale slightly if decomposed pillars already priced geometry
        geo_adj = geo_delta * (0.75 if has_decomposed else 1.0)
        score += geo_adj
        breakdown["track_geo"] = round(geo_adj, 1)

    # --- F. WET TRACK & OFF-THE-TURF PHYSICS ---
    wet_delta = 0.0
    if harness:
        pass  # these bonuses describe Thoroughbreds on dirt and turf, not limestone harness tracks
    elif any(k in cond_low for k in ["sloppy", "muddy", "sealed"]):
        if style == "E" and 1 <= bar_int <= 4:
            wet_delta += 3.5
        elif style == "P" and 1 <= bar_int <= 5:
            wet_delta += 1.0
        elif style == "C":
            wet_delta -= 3.0
    elif any(k in cond_low for k in ["heavy 8", "heavy 9", "heavy 10", "heavy"]):
        sd_score = valid_pillars.get("surface_dist", 75.0)
        if sd_score >= 85.0:
            wet_delta += 2.0
        elif sd_score <= 68.0:
            wet_delta -= 2.5

    if is_off_turf:
        if "off-turf" in risk_flag_str or "dirt risk" in risk_flag_str or "turf-to-dirt" in risk_flag_str:
            # Only apply partial additional cut if score wasn't already crushed below 75
            if score > 75.0:
                wet_delta -= 5.0

    if abs(wet_delta) >= 0.1:
        score += wet_delta
        breakdown["going_ott"] = round(wet_delta, 1)

    # --- G. LIVE OBSERVED CARD TRACK BIAS (User Real-Time Input!) ---
    bias_delta = 0.0
    lb = str(live_bias or "").lower()
    if "speed" in lb or "inside rail" in lb:
        if style == "E":
            bias_delta += 2.5
        elif style == "P":
            bias_delta += 1.5
        elif style == "C":
            bias_delta -= 2.5
        if 1 <= bar_int <= 4:
            bias_delta += 1.2
    elif "outside" in lb or "closer" in lb:
        if style in {"S", "C"}:
            bias_delta += 2.5
        elif style == "E":
            bias_delta -= 2.0
        if bar_int >= 5:
            bias_delta += 1.0
    elif "rail out" in lb:
        if style in {"E", "P"} and 1 <= bar_int <= 5:
            bias_delta += 2.5
        elif style == "C":
            bias_delta -= 2.5

    if abs(bias_delta) >= 0.1:
        score += bias_delta
        breakdown["live_bias"] = round(bias_delta, 1)

    final_score = round(max(55.0, min(99.0, score)), 1)
    return final_score, breakdown


# ==========================================
# 7. VALUE-AWARE DYNAMIC WAGER ENGINE
# ==========================================

def generate_value_wagers(race, is_sloppy_or_ott=False):
    """
    Calculates Value-Aware Tiered Win Bets (with Fair-Odds minimum thresholds),
    Dynamic Exacta Keys/Boxes, Trifecta Wheels, Value Overlays, and False Favorite
    alerts based on final ratings, probabilities, and morning line odds.
    """
    contenders = race.get("all_contenders", []) or race.get("selections", [])
    if not contenders:
        contenders = race.get("raw_features_dump", {}).get("contenders", [])

    if not contenders or len(contenders) < 2:
        return "<b>🎯 WIN:</b> PASS (Insufficient Field Size)"

    sorted_contenders = sorted(
        contenders,
        key=lambda x: float(x.get("rating", x.get("features", {}).get("ai_holistic_score", 0))),
        reverse=True,
    )

    top_pick = sorted_contenders[0]
    runner_2 = sorted_contenders[1]
    runner_3 = sorted_contenders[2] if len(sorted_contenders) > 2 else None

    top_score = float(top_pick.get("rating", top_pick.get("features", {}).get("ai_holistic_score", 0)))
    runner_2_score = float(runner_2.get("rating", runner_2.get("features", {}).get("ai_holistic_score", 0)))
    gap = round(top_score - runner_2_score, 1)

    top_num = str(top_pick.get("number", top_pick.get("program_number", "")))
    top_name = str(top_pick.get("name", top_pick.get("horse_name", "")))
    top_fair = top_pick.get("fair_odds", "")
    top_ev = top_pick.get("value_edge_pct")

    r2_num = str(runner_2.get("number", runner_2.get("program_number", "")))
    r3_num = str(runner_3.get("number", runner_3.get("program_number", ""))) if runner_3 else ""

    danger_horse = race.get("danger_horse") or {}
    danger_num = str(danger_horse.get("number", danger_horse.get("program_number", "")))
    danger_score = float(danger_horse.get("rating", 0)) if danger_horse else 0.0

    value_summary = race.get("value_summary") or {}
    best_overlay = value_summary.get("best_overlay")
    false_fav = value_summary.get("false_favorite")
    price_label = value_summary.get("price_label", "ML")

    wager_lines = []
    lock_threshold = 7.0 if is_sloppy_or_ott else 5.0
    fair_str = f" | Fair: {top_fair}" if top_fair else ""

    # 1. Value-Aware Tiered Win Strategy
    is_solo_lock = (top_score >= 90.0 and gap >= lock_threshold)
    is_severe_underlay = (top_ev is not None and top_ev <= -22.0)

    if is_solo_lock and not is_severe_underlay:
        wager_lines.append(
            f"<b>🎯 TIER 1 WIN:</b> $25 Win on <b>#{top_num} {top_name}</b> "
            f"(Solo Lock - Gap: +{gap:.1f} pts{fair_str})"
        )
    elif is_solo_lock and is_severe_underlay:
        wager_lines.append(
            f"<b>🎯 TIER 1 WIN (VALUE GUARD):</b> $10 Win on <b>#{top_num} {top_name}</b> "
            f"(Solo Lock +{gap:.1f} pts, but {price_label} underlay — key in Exotics/Multi-Race{fair_str})"
        )
    elif gap >= 3.0 and not is_severe_underlay:
        wager_lines.append(
            f"<b>🎯 BEST BET WIN:</b> $15 Win on <b>#{top_num} {top_name}</b> "
            f"(Gap: +{gap:.1f} pts{fair_str})"
        )
    elif gap >= 1.2 and not is_severe_underlay:
        wager_lines.append(
            f"<b>🎯 WIN:</b> $10 Win on <b>#{top_num} {top_name}</b> (Gap: +{gap:.1f} pts{fair_str})"
        )
    else:
        reason_pass = f"{price_label} Underlay" if is_severe_underlay else f"Tight Gap: +{gap:.1f} pts"
        wager_lines.append(
            f"<b>🎯 WIN:</b> PASS Win Wager ({reason_pass} on #{top_num} {top_name}{fair_str})"
        )

    # 2. Dynamic Exacta Strategy (Incorporates Top Overlay / Danger)
    overlay_num = str(best_overlay.get("number", "")) if best_overlay else ""
    if is_solo_lock:
        target_under = [r2_num]
        if r3_num and r3_num not in target_under:
            target_under.append(r3_num)
        for extra in [overlay_num, danger_num]:
            if extra and extra not in target_under and extra != top_num and len(target_under) < 3:
                target_under.append(extra)
        under_str = ", #".join(filter(None, target_under))
        cost = len(target_under) * 3
        wager_lines.append(
            f"<b>🎟️ $3 EXACTA KEY:</b> #{top_num} over (#{under_str}) [${cost} total stake]"
        )
    else:
        box_targets = [top_num, r2_num]
        if overlay_num and overlay_num not in box_targets:
            box_targets.append(overlay_num)
        elif danger_num and danger_num not in box_targets:
            box_targets.append(danger_num)
        elif r3_num and r3_num not in box_targets:
            box_targets.append(r3_num)
        box_str = ", #".join(filter(None, box_targets))
        box_cost = 12 if len(box_targets) == 3 else 4
        wager_lines.append(
            f"<b>🎟️ $2 EXACTA BOX:</b> #{box_str} [${box_cost} total stake]"
        )

    # 3. Value Overlay Side-Car / Danger Play
    if best_overlay and str(best_overlay.get("number", "")) != top_num:
        ov_num = best_overlay.get("number", "")
        ov_name = best_overlay.get("name", "")
        ov_ev = best_overlay.get("value_edge_pct", 0)
        ov_ml = best_overlay.get("live_odds") or best_overlay.get("ml_odds", "")
        ov_fair = best_overlay.get("fair_odds", "")
        wager_lines.append(
            f"<b>💎 VALUE OVERLAY:</b> $5 Win/Place on <b>#{ov_num} {ov_name}</b> "
            f"({price_label} {ov_ml} vs Fair {ov_fair} | +{ov_ev:.0f}% EV)"
        )
    elif danger_horse and danger_num and danger_num != top_num:
        danger_gap = top_score - danger_score
        if gap < lock_threshold and danger_gap <= 4.0:
            danger_name = str(danger_horse.get("name", danger_horse.get("horse_name", "")))
            wager_lines.append(
                f"<b>⚠️ DANGER OVERLAY:</b> $5 Win/Place Side-Car on <b>#{danger_num} {danger_name}</b>"
            )

    # 4. False Favorite Alert
    if false_fav:
        wager_lines.append(f"<b>🚨 FALSE FAVORITE FADE:</b> {false_fav['reason']}")

    return "<br>".join(wager_lines)


def generate_multi_race_anchors_v2(all_races):
    """
    Identifies Solo Locks & consecutive Lock sequences using FINAL locally-adjusted
    ratings (fixing the bug where raw pre-adjustment scores were used).
    """
    locks = []
    for race in all_races:
        contenders = race.get("all_contenders") or race.get("selections") or []
        if len(contenders) >= 2:
            sorted_c = sorted(contenders, key=lambda x: float(x.get("rating", 0)), reverse=True)
            top = sorted_c[0]
            gap = float(top.get("rating", 0)) - float(sorted_c[1].get("rating", 0))
            lock_thresh = 7.0 if race.get("is_sloppy_or_ott") else 5.0
            if float(top.get("rating", 0)) >= 90.0 and gap >= lock_thresh:
                locks.append((
                    int(race.get("number", 0)),
                    str(top.get("number", "")),
                    str(top.get("name", "")),
                    round(gap, 1),
                ))

    multi_tickets = []
    for i in range(len(locks) - 1):
        r1_num, r1_pgm, r1_horse, g1 = locks[i]
        r2_num, r2_pgm, r2_horse, g2 = locks[i + 1]
        if r2_num == r1_num + 1:
            multi_tickets.append(
                f"<b>🔥 CONSECUTIVE LOCK SEQUENCE (R{r1_num} ➔ R{r2_num}):</b> "
                f"Single <b>#{r1_pgm} {r1_horse}</b> (+{g1}) in R{r1_num} & "
                f"<b>#{r2_pgm} {r2_horse}</b> (+{g2}) in R{r2_num} on rolling Pick 3/4/DD tickets."
            )

    return multi_tickets


# ==========================================
# 8. SMART PDF RACE PAGE SLICER (PyMuPDF)
# ==========================================


# A race's text is only used when all of it fits; it is never cut short.
MAX_RACE_TEXT_CHARS = 120000

_CONTINUED_PATTERNS = [
    re.compile(r"\bRace\s*#?\s*(\d{1,2})\s+continued\b", re.IGNORECASE),
    re.compile(r"\bcontinued from previous page\b[^\n]*?\bRace:\s*(\d{1,2})\b", re.IGNORECASE),
]


# "6 Furlongs   BELMONT PARK - Thursday, December 31, 2026": the top of a race's first page in the US program
_US_RACE_START_RE = re.compile(
    r"^\s*(?:about\s+)?\d[^\n]{0,60}?\b(?:furlongs?|miles?|mile\(s\)|yards)\b[^\n]* - \w+day, \w+ \d{1,2}, \d{4}", re.IGNORECASE
)


def _compact_page_text(text):
    """Collapses layout padding, which is about half of a sorted PDF page's characters."""
    text = re.sub(r"[ \t]{3,}", "  ", text or "")
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def _race_pages_from_labels(page_texts):
    """
    Maps races to pages for programs that label continuation pages ("Race 4 continued",
    "Continued from previous page ... Race: 4") but not always the page a race starts on.
    Returns {} when the program has no such labels.
    """
    labels = []
    has_continued = False
    for text in page_texts:
        found = None
        for pat in _CONTINUED_PATTERNS:
            m = pat.search(text[:1400])
            if m:
                found = (int(m.group(1)), True)
                has_continued = True
                break
        if not found and re.search(r"\bRace Number\b", text[:600], re.IGNORECASE):
            # The number is printed on its own line a few lines below the "Race Number" heading
            m = re.search(r"^\s*(\d{1,2})\s*$", text[:2500], re.MULTILINE)
            if m:
                found = (int(m.group(1)), False)
        labels.append(found)
    if not has_continued:
        return {}
    # Cover and statistics pages come before the first race and belong to none
    first_start = next((i for i, text in enumerate(page_texts) if _US_RACE_START_RE.search(text)), 0)
    if any(labels[:first_start]):
        first_start = 0

    pages = {}
    pending = []  # unlabelled pages since the last labelled one
    prev_race = 0
    for idx, label in enumerate(labels):
        if label is None:
            if idx >= first_start:
                pending.append(idx)
            continue
        race, is_continuation = label
        if race < prev_race:
            return {}
        if race > prev_race:
            new_races = list(range(prev_race + 1, race + 1))
            if not is_continuation:
                new_races.pop()  # this page is itself the start of `race`
            if len(pending) == len(new_races):
                for r, p in zip(new_races, pending):
                    pages.setdefault(r, []).append(p)
            elif is_continuation and pending:
                # Cover or info pages came first, so only the page just before is certain
                pages.setdefault(race, []).append(pending[-1])
        elif pending:
            pages.setdefault(race, []).extend(pending)
        pages.setdefault(race, []).append(idx)
        prev_race = race
        pending = []
    return pages


def _race_pages_from_headers(page_texts, total_races):
    """Maps races to pages using "Race 4" style headings at the top of each race's first page."""
    header_patterns = [
        re.compile(r"(?:^|\n)\s*(?:RACE|Race)\s*#?\s*(\d{1,2})\b"),
        re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\s+Race\b", re.IGNORECASE),
        re.compile(r"(?:^|\n)\s*R(\d{1,2})\b\s*[-:\s]"),
    ]
    starts = {}  # race -> (page, True when another race's runners sit above the heading)
    for p_idx, text in enumerate(page_texts):
        top_chunk = text[:1400]
        for pat in header_patterns:
            hits = [m for m in pat.finditer(top_chunk) if 1 <= int(m.group(1)) <= total_races]
            for m in hits:
                r_id = int(m.group(1))
                prev_max = max((v[0] for v in starts.values()), default=-1)
                if r_id not in starts and (r_id == 1 or p_idx >= prev_max):
                    above = len(re.sub(r"\s", "", top_chunk[: m.start()]))
                    starts[r_id] = (p_idx, above > 200)
            if hits:
                break

    ordered = sorted(starts.items(), key=lambda kv: (kv[1][0], kv[0]))
    pages = {}
    for idx, (r_num, (start_p, _)) in enumerate(ordered):
        if idx + 1 < len(ordered):
            next_p, next_shares_page = ordered[idx + 1][1]
            end_p = next_p if (next_p == start_p or next_shares_page) else next_p - 1
        else:
            end_p = len(page_texts) - 1
        pages[r_num] = list(range(start_p, end_p + 1))
    return pages


def map_race_text(page_texts, total_races):
    """
    Returns {race_num: {"pages": [idx...], "text": str}} holding each race's COMPLETE text.
    A race that can't be located, or is too long to send whole, is left out so the
    caller falls back to the full PDF for it.
    """
    pages_by_race = _race_pages_from_labels(page_texts) or _race_pages_from_headers(page_texts, total_races)
    pages_by_race = {r: p for r, p in pages_by_race.items() if 1 <= r <= total_races}

    # Require at least 60% of races cleanly located to trust slicing
    if len(pages_by_race) < max(1, int(total_races * 0.6)):
        return {}

    slices = {}
    for r_num, pages in sorted(pages_by_race.items()):
        text = "\n\n--- PAGE BREAK ---\n\n".join(_compact_page_text(page_texts[p]) for p in pages)
        if len(text) <= MAX_RACE_TEXT_CHARS:
            slices[r_num] = {"pages": pages, "text": text}
    return slices


def slice_pdf_pages_by_race(pdf_path, total_races):
    """
    Maps each race number (1..total_races) to its exact PDF page indices and complete
    extracted text using PyMuPDF (fitz).

    Returns dict: {race_num: {"pages": [idx...], "text": str}} or {} if PDF is
    image-scanned / non-sliceable (caller seamlessly falls back to full remote_file).
    """
    try:
        import fitz

        doc = fitz.open(pdf_path)
        page_texts = []
        for page in doc:
            try:
                page_texts.append(page.get_text("text", sort=True) or "")
            except Exception:
                page_texts.append(page.get_text("text") or "")
        doc.close()
        # If scanned image PDF (< 120 chars/page average), fall back to vision PDF API
        if sum(len(t.strip()) for t in page_texts) < max(400, len(page_texts) * 120):
            return {}
        return map_race_text(page_texts, total_races)
    except Exception:
        return {}


# ==========================================
# 9. HARNESS RACING
# ==========================================

# "1 MILE TROT      HARRAH'S PHILADELPHIA - Thursday Evening December 31, 2026": starts each race
# in this harness program. The race number is not printed on the page.
_HARNESS_RACE_PAGE_RE = re.compile(
    r"^\s*\d[\d /]*\s*MILES?\s+(?:TROT|PACE)\b[^\n]* - \w+day\b", re.IGNORECASE
)
# "1st: 1 Mile Trot, Purse $16026" on the entries pages at the front
_HARNESS_ENTRY_RE = re.compile(
    r"^\s*(\d{1,2})(?:st|nd|rd|th):\s*(\d[\d /]*\s*Miles?)\s+(Trot|Pace)\b[^\n]*$", re.IGNORECASE | re.MULTILINE
)
_HARNESS_ENTRY_NUMBER_RE = re.compile(r"^[ \t]*\d{1,2}[A-Z]?[ \t]*$", re.MULTILINE)
_HARNESS_ENTRY_RUNNER_RE = re.compile(
    r"^[ \t]*(\d{1,2}[A-Z]?)[ \t]*\n([^\n]+?) \((\d+-\d+|even|scr?)\)", re.IGNORECASE | re.MULTILINE
)

HARNESS_PROGRAM_KEY = (
    "How to read this program's past performance lines. Small raised digits are fifths of a second in times"
    " and lengths in running positions, and text copied from the PDF runs them together:"
    " '564' is 56.4, '1251' is 1:25.1, '1541' is 1:54.1, '284' is 28.4; '21\u00bd' is 2nd by 1\u00bd lengths, '33\u00be' is 3rd"
    " by 3\u00be lengths, '1nk' is 1st by a neck and '1020\u00be' is 10th by 20\u00be lengths."
    " 'o' after a position is parked outside and 'oo' is three wide, 'x' is a break in stride, 'i' is interference,"
    " and 'QUA' is a qualifier (not a betting race). A line reads: date, race and track with its size (no size means a half-mile track,"
    " M1 is the one-mile Meadowlands, Wbsb is Woodbine Mohawk), condition, purse and class, leader's times at the quarter,"
    " half, three-quarters and finish, then this horse's post, its position at the quarter, half, three-quarters, stretch and"
    " finish, its own last quarter, its own finish time, its odds and its driver."
)


def is_harness_race(race_dist="", race_surf="", track_profile=None):
    """True for a trot or pace, or any race at a track that only races harness horses."""
    if re.search(r"\b(?:trot|pace)\b", f"{race_dist} {race_surf}", re.IGNORECASE):
        return True
    profile = track_profile or {}
    return "HARNESS" in str(profile.get("region_group", "")).upper() and not profile.get("dual_catalog")


def choose_system_file(category, region, track=""):
    """The rules file for a meeting. Harness comes first: the other files are for Thoroughbreds."""
    if "HARNESS" in str(category).upper():
        return "system_harness.md"
    if "UK" in str(track).upper().split():
        return "system_uk.md"
    return {
        "AUSTRALIA": "system_aus.md",
        "NEW ZEALAND": "system_aus.md",
        "EUROPE": "system_uk.md",
        "ASIA": "system_asia.md",
    }.get(str(region).upper(), "system_usa.md")


def read_harness_program(pdf_bytes):
    """
    Returns {race_num: {"distance", "gait", "runners": [...], "pdf": bytes of that race's pages}}
    for a harness program with entries at the front and one race per page after them.
    Returns {} for any other program, or when the two parts don't agree.
    """
    try:
        import fitz

        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            sorted_texts = [page.get_text("text", sort=True) or "" for page in doc]
            races = read_harness_entries([page.get_text("text") or "" for page in doc])
            pages = harness_race_pages(sorted_texts)
            if not races or sorted(races) != sorted(pages):
                return {}
            for race_num, page_nums in pages.items():
                first_page = re.sub(r"\s+", " ", sorted_texts[page_nums[0]][:200]).upper()
                if f"{races[race_num]['distance']} {races[race_num]['gait']}".upper() not in first_page:
                    return {}
                with fitz.open() as part:
                    for page_num in page_nums:
                        part.insert_pdf(doc, from_page=page_num, to_page=page_num)
                    races[race_num]["pdf"] = part.tobytes(garbage=3, deflate=True)
            return races
    except Exception:
        return {}


def read_harness_entries(page_texts):
    """Every race's distance, gait and runners, from a harness program's entries pages."""
    races = {}
    for text in page_texts:
        heads = list(_HARNESS_ENTRY_RE.finditer(text))
        for i, head in enumerate(heads):
            block = text[head.end(): heads[i + 1].start() if i + 1 < len(heads) else len(text)]
            runners = [
                {"number": m.group(1), "name": m.group(2).strip(), "morning_line_odds": m.group(3)}
                for m in _HARNESS_ENTRY_RUNNER_RE.finditer(block)
            ]
            every_runner_read = len(runners) == len(_HARNESS_ENTRY_NUMBER_RE.findall(block)) >= 2
            if int(head.group(1)) in races or not every_runner_read:
                return {}
            races[int(head.group(1))] = {
                "distance": " ".join(head.group(2).split()), "gait": head.group(3).title(), "runners": runners,
            }
    return races


def harness_race_pages(page_texts):
    """{race_num: [page indexes]}, counting race pages in order. Returns {} if the count is ever in doubt."""
    pages, race = {}, 0
    for idx, text in enumerate(page_texts):
        continued = _CONTINUED_PATTERNS[1].search(text[:1400])
        if continued:
            if int(continued.group(1)) != race:
                return {}
            pages[race].append(idx)
        elif _HARNESS_RACE_PAGE_RE.match(text):
            race += 1
            pages[race] = [idx]
    return pages


def harness_post_adjustment(post, gait, track_profile):
    """
    Rating points for a post, from the track's published starts and wins ("post_stats").
    ln(post's win rate / average) x 5.5 is the full effect on the win-probability scale
    (tau in compute_field_probabilities_and_value). Half is used, because the model may already
    have allowed for the post and better horses may draw better posts. Small samples shrink to zero.
    """
    stats = (track_profile or {}).get("post_stats") or {}
    table = stats.get(str(gait or "").lower()) or stats.get("all")
    if not table or not 1 <= post <= len(table["starts"]):
        return 0.0
    starts, wins = table["starts"], table["wins"]
    average = sum(wins) / sum(starts)
    rate = (wins[post - 1] + 100 * average) / (starts[post - 1] + 100)
    return max(-4.0, min(4.0, 0.5 * 5.5 * math.log(rate / average)))


# ==========================================
# 10. TODAY'S SURFACE (checked against the program, never guessed)
# ==========================================

DIRT, ALL_WEATHER, TURF = "Dirt", "All Weather", "Turf"

_SURFACE_WORDS = [
    (ALL_WEATHER, re.compile(r"all[\s\-]?weather|tapeta|poly(?:track)?\b|synth|\bawt\b", re.IGNORECASE)),
    (TURF, re.compile(r"turf|grass", re.IGNORECASE)),
    (DIRT, re.compile(r"dirt", re.IGNORECASE)),
]

# "7 1/2 Furlongs Turf      FAIR GROUNDS - Thursday, December 31, 2026" (US program): the first
# line of each race. The surface is printed only for turf; dirt and all-weather look the same.
_US_RACE_HEADER_RE = re.compile(
    r"^\s*(\d[\d /]*(?:Furlongs?|Mile\(s\)|Miles?|M(?: \d+ Yards)?)\b[^\n]*?)\s{2,}[^\n]*? - \w+day,? (\w+ \d{1,2}, \d{4})",
)

# How the same program marks the surface of past races, as its text comes out of the PDF
US_PROGRAM_KEY = (
    "In the past performance lines of this program, a letter just before a race's distance is its surface:"
    " u = all-weather (synthetic), D = turf, d = inner turf, x = taken off the turf, no letter = dirt."
    " For example 'u 5 1/2f' is an all-weather race and '6f' is a dirt race."
)


def name_surface(text):
    """The surface named in the text (Dirt, All Weather or Turf), or "" when none is."""
    for surface, pattern in _SURFACE_WORDS:
        if pattern.search(str(text or "")):
            return surface
    return ""


def read_us_race_headers(page_texts):
    """
    Returns ({race_num: printed surface or ""}, card date or None) for US programs that start
    each race on its own page. Returns ({}, None) for any other program.
    """
    surfaces, card_date, race = {}, None, 0
    for text in page_texts:
        continued = _CONTINUED_PATTERNS[1].search(text[:1400])
        if continued:
            if int(continued.group(1)) != race:
                return {}, None  # lost count, so don't claim to know any race
            continue
        header = _US_RACE_HEADER_RE.match(text)
        if header and not re.search(r"\b(?:trot|pace)\b", header.group(1), re.IGNORECASE):
            race += 1
            surfaces[race] = name_surface(header.group(1))
            try:
                card_date = datetime.strptime(header.group(2), "%B %d, %Y").date()
            except ValueError:
                pass
    return surfaces, card_date


def read_us_race_headers_from_pdf(pdf_bytes):
    """read_us_race_headers for an uploaded PDF. Returns ({}, None) if it can't be read."""
    try:
        import fitz

        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            return read_us_race_headers([page.get_text("text", sort=True) or "" for page in doc])
    except Exception:
        return {}, None


def non_turf_surfaces(track_profile):
    """Which of Dirt and All Weather a track has, from its profile. Empty when the profile doesn't say."""
    found = set()
    courses = (track_profile or {}).get("courses")
    for course in courses.values() if isinstance(courses, dict) else []:
        surface = name_surface(course.get("surface") if isinstance(course, dict) else course)
        if surface in (DIRT, ALL_WEATHER):
            found.add(surface)
    return found


def scheduled_surface(track_profile, card_date):
    """The one surface the track races on that day, or "" when its schedule doesn't say."""
    day = str(card_date or "")[:10]
    for period in (track_profile or {}).get("racing_surface_schedule", []):
        if period["from"] <= day <= period["to"]:
            return period["surface"]
    return ""


def resolve_race_surface(printed, main_surface, all_weather_races, race_num, track_profile, off_turf=False):
    """
    Today's surface for one race. `printed` is what the program says; `main_surface` is the
    confirmed surface for races the program doesn't mark. Returns "" when nobody has said.
    """
    if printed == TURF:
        if off_turf:
            return (track_profile or {}).get("off_turf_surface") or DIRT
        return TURF
    if printed:
        return printed
    if race_num in all_weather_races:
        return ALL_WEATHER
    return main_surface


def set_distance_surface(distance_surface, surface):
    """Replaces whatever surface the text names: ("6 Furlongs Dirt", "All Weather") -> "6 Furlongs All Weather"."""
    distance = re.sub(
        r"\(?\b(?:(?:main|inner|outer|widener)\s+)?(?:all[\s\-]?weather|tapeta|polytrack|poly|synthetic|awt|turf|grass|dirt)\b(?:\s+(?:track|course))?\)?",
        " ", str(distance_surface or ""), flags=re.IGNORECASE,
    )
    return f"{' '.join(distance.split()).strip(' ,-')} {surface}".strip()


# ==========================================
# 11. FIELD CHECK (catches runners dropped between the card and the ratings)
# ==========================================

# "Le Smoke (NZ) (128)  35 To 1  Sire: ..." with the number a line or two below (Australian program)
_CARD_AU_RE = re.compile(
    r"^[ \t]*(\S[^\n]*?) \(\d{2,3}\)[^\n]*?(?<!Dam )\bSire:[^\n]*\n(?:[^\n]*\n){0,3}?[ \t]*(\d{1,2}[A-Za-z]?)\.(?=\s)",
    re.MULTILINE,
)
# " 1  LUIS SAEZ ..." and then "CLAY SOLDIER <  121  [...]  Lifetime: ..." (US program)
_CARD_US_RE = re.compile(
    r"^[ \t]*(\d{1,2}[A-Z]?)[ \t]+[^\n]*\n[ \t]*([A-Z][A-Z'’.,\- ]*[A-Z.](?: \([A-Z]{2,3}\))?)[^\n]*?\d{3}[^\n]*?\bLifetime:",
    re.MULTILINE,
)
_RUNNERS_LINE_RE = re.compile(r"^\W*RUNNERS\W*:\s*(.+)$", re.MULTILINE | re.IGNORECASE)


def runner_key(name):
    """Name key that ignores case, punctuation and country suffixes such as (NZ)."""
    base = re.sub(r"\([^)]*\)", "", str(name or "").lower())
    return re.sub(r"[^a-z0-9]", "", base)


def _number_key(num):
    """Program number without the 'e' that marks an Australian emergency (17e -> 17)."""
    return re.sub(r"(?<=\d)E$", "", str(num or "").strip().lstrip("#").upper())


def list_card_runners(card_text, parsed_sheet=""):
    """
    Lists every runner on the race card as {"number", "name"}. Reads them straight from the
    card text when its layout is known, else from the 'RUNNERS:' line the parser is asked for.
    """
    found = [(m.group(2), m.group(1)) for m in _CARD_AU_RE.finditer(card_text or "")]
    if not found:
        found = [(m.group(1), m.group(2)) for m in _CARD_US_RE.finditer(card_text or "")]
    if not found:
        m = _RUNNERS_LINE_RE.search(parsed_sheet or "")
        for part in m.group(1).split(";") if m else []:
            pm = re.match(r"^\W*(\d{1,2}[A-Za-z]?)\s*[|.:\-)]\s*(.+?)[\s*.]*$", part)
            if pm:
                found.append((pm.group(1), pm.group(2)))
    seen, out = set(), []
    for number, name in found:
        k = runner_key(name)
        if k and k not in seen:
            seen.add(k)
            out.append({"number": number, "name": name.strip()})
    return out


def names_missing_from_text(names, text):
    """Names that do not appear anywhere in `text`."""
    hay = re.sub(r"[^a-z0-9]", "", str(text or "").lower())
    return [n for n in names if runner_key(n) not in hay]


def find_missing_runners(runners, contenders, race_num, parsed_scratches):
    """
    Names of card runners that were neither rated nor scratched. Emergencies (17e) are
    skipped, because most never get a start.
    """
    rated = {runner_key(h.get("horse_name", h.get("name", ""))) for h in contenders or []}
    as_contenders = [
        {"program_number": r["number"], "horse_name": r["name"]}
        for r in runners
        if not re.search(r"\de$", r["number"])
    ]
    active, _ = filter_scratched_contenders(as_contenders, race_num, parsed_scratches)
    return [h["horse_name"] for h in active if runner_key(h["horse_name"]) not in rated]


def merge_contenders(existing, extra):
    """Adds contenders from a follow-up reply without duplicating anyone already rated."""
    have = {runner_key(h.get("horse_name", "")) for h in existing}
    merged = list(existing)
    for h in extra or []:
        k = runner_key(h.get("horse_name", ""))
        if k and k not in have:
            have.add(k)
            merged.append(h)
    return merged


def compute_engine_version(base_dir):
    """Short fingerprint of the logic behind a pick, so results can be compared by version."""
    digest = hashlib.sha256()
    # Only the analysis itself counts, so changing a button or page doesn't start a new version
    with open(os.path.join(base_dir, "app2.py"), encoding="utf-8") as f:
        source = f.read()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and node.name == "analyze_card":
            digest.update(ast.dump(node).encode())
    paths = [os.path.join(base_dir, "handicapping_engine.py")]
    logic_dir = os.path.join(base_dir, "logic")
    if os.path.isdir(logic_dir):
        paths += [os.path.join(logic_dir, f) for f in sorted(os.listdir(logic_dir)) if f.endswith(".md")]
    paths.append(os.path.join(base_dir, "data", "optimized_weights.json"))
    for path in paths:
        if os.path.exists(path):
            with open(path, "rb") as f:
                digest.update(f.read().replace(b"\r\n", b"\n"))
    return digest.hexdigest()[:10]
