"""
Exacta AI — True Historical Replay Multi-Track Optimizer (v2.0)

Replays graded races from master_betting_history.db using the EXACT SAME
scoring engine (`handicapping_engine.calculate_composite_rating`) used live
in app2.py. Optimizes feature weights (and 6-pillar weights when v8 data is
available) against real Top-1 Win%, Top-3 Exacta Hit%, and Flat-Bet Win ROI,
with L2 shrinkage toward balanced priors so small track samples never overfit.
"""

import itertools
import json
import os
import sqlite3

from handicapping_engine import (
    DEFAULT_PILLAR_WEIGHTS,
    DEFAULT_TRACK_WEIGHTS,
    analyze_race_pace_map,
    calculate_composite_rating,
    normalize_track_key,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
LOGS_DIR = os.path.join(BASE_DIR, "logs")
DB_PATH = os.path.join(LOGS_DIR, "master_betting_history.db")
TRACKS_DIR = os.path.join(BASE_DIR, "tracks")
OUTPUT_PATH = os.path.join(DATA_DIR, "optimized_weights.json")

os.makedirs(DATA_DIR, exist_ok=True)


def load_track_profile(track_name):
    filename = f"{track_name.lower().replace(' ', '_').replace('-', '_')}.json"
    filepath = os.path.join(TRACKS_DIR, filename)
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def is_likely_synthetic_row(row):
    """
    Detects simulated rows created by populate_july_results.py (which left
    place_payout == 0 and show_payout == 0 and had ai_model IS NULL).
    """
    ai_model = row.get("ai_model")
    raw_f = row.get("raw_features")
    place_pay = float(row.get("place_payout") or 0.0)
    show_pay = float(row.get("show_payout") or 0.0)
    return (not ai_model) and (not raw_f) and (place_pay == 0.0) and (show_pay == 0.0)


def load_replayable_races():
    """Loads deduplicated graded races that contain stored raw_features JSON."""
    if not os.path.exists(DB_PATH):
        return [], 0

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()

    preds = {}
    for r in c.execute("SELECT * FROM predictions ORDER BY id ASC"):
        row = dict(r)
        key = (
            str(row.get("date") or "")[:10],
            normalize_track_key(row.get("track") or ""),
            str(row.get("race_number") or "").strip(),
        )
        preds[key] = row

    results = {}
    for r in c.execute("SELECT * FROM results"):
        row = dict(r)
        key = (
            str(row.get("date") or "")[:10],
            normalize_track_key(row.get("track") or ""),
            str(row.get("race_number") or "").strip(),
        )
        results[key] = row

    conn.close()

    replayable = []
    synthetic_skipped = 0
    for key, p in preds.items():
        if key not in results:
            continue
        res = results[key]
        win_num = str(res.get("win_num") or "").strip().lstrip("#")
        if not win_num or win_num.lower() in {"none", "nan", "cancelled"}:
            continue

        merged = {**p, **res}
        if is_likely_synthetic_row(merged):
            synthetic_skipped += 1
            continue

        raw_str = p.get("raw_features")
        if not raw_str:
            continue
        try:
            raw_obj = json.loads(raw_str)
            contenders = raw_obj.get("contenders", []) if isinstance(raw_obj, dict) else []
            if not isinstance(contenders, list) or len(contenders) < 2:
                continue
        except Exception:
            continue

        replayable.append({
            "track": str(p.get("track") or "").replace("_", " ").strip(),
            "track_key": normalize_track_key(p.get("track") or ""),
            "distance": str(p.get("distance") or raw_obj.get("distance_surface") or ""),
            "surface": str(p.get("surface") or ""),
            "condition": str(p.get("condition") or ""),
            "win_num": win_num,
            "place_num": str(res.get("place_num") or "").strip().lstrip("#"),
            "win_payout": float(res.get("win_payout") or 0.0),
            "contenders": contenders,
        })

    return replayable, synthetic_skipped


def evaluate_weight_vector(races, weights, track_profile=None):
    """
    Replays every race in `races` under candidate `weights` using the exact live
    scoring function. Returns composite objective combining Top-1 Win%, Top-3
    Exacta Box%, and Flat-Bet Win ROI, regularized gently toward domain priors.
    """
    if not races:
        return -999.0, 0.0, 0.0

    wins = 0
    ex3_hits = 0
    staked = 0.0
    returned = 0.0

    for race in races:
        conts = race["contenders"]
        pace_map = analyze_race_pace_map(
            conts, race_dist=race["distance"], race_surf=race["surface"]
        )
        scored = []
        for h in conts:
            feats = h.get("features", {}) if isinstance(h.get("features"), dict) else {}
            pnum = str(h.get("program_number", h.get("number", ""))).strip().lstrip("#")
            bar = str(h.get("barrier", "")).strip()
            rating, _ = calculate_composite_rating(
                feats,
                track_name=race["track"],
                track_weights=weights,
                pace_map=pace_map,
                program_num=pnum,
                barrier_num=bar,
                race_surf=race["surface"],
                race_dist=race["distance"],
                field_size=len(conts),
                track_cond=race["condition"],
                track_profile=track_profile,
            )
            scored.append((rating, pnum))

        scored.sort(key=lambda x: x[0], reverse=True)
        top1 = scored[0][1]
        top3 = {x[1] for x in scored[:3]}

        if top1 == race["win_num"]:
            wins += 1
            if race["win_payout"] > 0:
                returned += race["win_payout"]
        if race["win_payout"] > 0:
            staked += 2.0

        if race["win_num"] in top3 and race["place_num"] and race["place_num"] in top3:
            ex3_hits += 1

    n = len(races)
    win_pct = (wins / n) * 100.0
    ex3_pct = (ex3_hits / n) * 100.0
    roi_pct = ((returned - staked) / staked * 100.0) if staked > 0 else 0.0

    # L2 shrinkage penalty toward balanced defaults so tiny samples don't chase noise
    prior = DEFAULT_TRACK_WEIGHTS
    reg_strength = 2.0 / max(n, 1)
    l2_pen = reg_strength * (
        (weights["lone_speed_bonus"] - prior["lone_speed_bonus"]) ** 2
        + (weights["trouble_trip_bonus"] - prior["trouble_trip_bonus"]) ** 2
        + (weights["sprint_route_bonus"] - prior["sprint_route_bonus"]) ** 2
    )

    # Objective: 55% Win Rate + 25% Top-3 Exacta Hit Rate + 20% capped ROI - shrinkage
    capped_roi = max(-50.0, min(80.0, roi_pct))
    objective = (0.55 * win_pct) + (0.25 * ex3_pct) + (0.20 * capped_roi) - l2_pen
    return round(objective, 3), round(win_pct, 1), round(roi_pct, 1)


def run_optimization():
    print("===========================================================")
    print("  Exacta AI — Historical Replay Multi-Track Optimizer v2.0 ")
    print("===========================================================")

    if not os.path.exists(DB_PATH):
        print(f"Error: Database not found at {DB_PATH}")
        return

    races, synthetic_skipped = load_replayable_races()
    print(f"Loaded {len(races)} real replayable graded races with stored raw_features.")
    if synthetic_skipped:
        print(f"Skipped {synthetic_skipped} legacy/simulated rows without raw_features or official payouts.")

    if not races:
        print("No real graded races with raw_features found yet.")
        print("Enter official results in Tab 3 after running cards to enable empirical optimization.")
        return

    # Group races by normalized track key (merges 'Del_Mar' and 'Del Mar' cleanly!)
    by_track = {}
    canonical_names = {}
    for r in races:
        tk = r["track_key"]
        by_track.setdefault(tk, []).append(r)
        if tk not in canonical_names or "_" not in r["track"]:
            canonical_names[tk] = r["track"].replace("_", " ").title()

    # Load existing weights cleanly (preserving entries for tracks without new replay data)
    existing_weights = {}
    if os.path.exists(OUTPUT_PATH):
        try:
            with open(OUTPUT_PATH, "r", encoding="utf-8") as f:
                raw_existing = json.load(f)
            # Deduplicate underscore/space duplicates on load
            for k, v in raw_existing.items():
                if k in {"lone_speed_bonus", "trouble_trip_bonus", "sprint_route_bonus"}:
                    continue
                clean_k = k.replace("_", " ").strip()
                if clean_k not in existing_weights:
                    existing_weights[clean_k] = v
        except Exception:
            existing_weights = {}

    # Sensible, anti-overfit exploration grid (matches calculate_composite_rating bounds)
    lone_speed_grid = [1.5, 2.5, 3.5, 4.5, 5.5]
    trouble_trip_grid = [1.0, 2.0, 3.0, 4.0]
    sprint_route_grid = [-3.0, -1.5, 0.0, 1.0]

    # Step 1: Global baseline calibration across ALL real replayable races
    best_global_obj = -9999.0
    best_global_w = dict(DEFAULT_TRACK_WEIGHTS)
    best_global_stats = (0.0, 0.0)

    for ls, tt, sr in itertools.product(lone_speed_grid, trouble_trip_grid, sprint_route_grid):
        cand = {
            "lone_speed_bonus": ls,
            "trouble_trip_bonus": tt,
            "sprint_route_bonus": sr,
            "bounce_penalty": DEFAULT_TRACK_WEIGHTS["bounce_penalty"],
            "pillar_weights": dict(DEFAULT_PILLAR_WEIGHTS),
        }
        obj, w_pct, roi = evaluate_weight_vector(races, cand)
        if obj > best_global_obj:
            best_global_obj = obj
            best_global_w = cand
            best_global_stats = (w_pct, roi)

    print(
        f"\n[Global Baseline ({len(races)} races)] Win%: {best_global_stats[0]:.1f}% | "
        f"Flat $2 ROI: {best_global_stats[1]:+.1f}% | "
        f"Weights: LS={best_global_w['lone_speed_bonus']}, TT={best_global_w['trouble_trip_bonus']}, SR={best_global_w['sprint_route_bonus']}"
    )

    # Step 2: Track-specific empirical optimization (requires >= 5 real graded races per track)
    updated_count = 0
    for tk, track_races in sorted(by_track.items(), key=lambda kv: -len(kv[1])):
        t_name = canonical_names[tk]
        if len(track_races) < 5:
            print(f" -> {t_name}: only {len(track_races)} real graded races (< 5 min); keeping global/prior weights.")
            continue

        profile = load_track_profile(t_name)
        best_obj = -9999.0
        best_w = dict(best_global_w)
        best_win = 0.0
        best_roi = 0.0

        for ls, tt, sr in itertools.product(lone_speed_grid, trouble_trip_grid, sprint_route_grid):
            cand = {
                "lone_speed_bonus": ls,
                "trouble_trip_bonus": tt,
                "sprint_route_bonus": sr,
                "bounce_penalty": DEFAULT_TRACK_WEIGHTS["bounce_penalty"],
                "pillar_weights": dict(DEFAULT_PILLAR_WEIGHTS),
            }
            obj, w_pct, roi = evaluate_weight_vector(track_races, cand, track_profile=profile)
            if obj > best_obj:
                best_obj = obj
                best_w = cand
                best_win = w_pct
                best_roi = roi

        # Shrink per-track weights toward global baseline proportional to sample size (full weight at 25+ races)
        alpha = min(1.0, len(track_races) / 25.0)
        shrunk_w = {
            "lone_speed_bonus": round(alpha * best_w["lone_speed_bonus"] + (1 - alpha) * best_global_w["lone_speed_bonus"], 2),
            "trouble_trip_bonus": round(alpha * best_w["trouble_trip_bonus"] + (1 - alpha) * best_global_w["trouble_trip_bonus"], 2),
            "sprint_route_bonus": round(alpha * best_w["sprint_route_bonus"] + (1 - alpha) * best_global_w["sprint_route_bonus"], 2),
            "bounce_penalty": DEFAULT_TRACK_WEIGHTS["bounce_penalty"],
            "pillar_weights": dict(DEFAULT_PILLAR_WEIGHTS),
        }

        existing_weights[t_name] = {
            "races_evaluated": len(track_races),
            "best_win_pct": f"{best_win:.1f}%",
            "flat_win_roi": f"{best_roi:+.1f}%",
            "weights": shrunk_w,
        }
        updated_count += 1
        print(
            f" -> {t_name} ({len(track_races)} races): Win% {best_win:.1f}% | ROI {best_roi:+.1f}% | "
            f"Shrunk Weights: LS={shrunk_w['lone_speed_bonus']}, TT={shrunk_w['trouble_trip_bonus']}, SR={shrunk_w['sprint_route_bonus']}"
        )

    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(existing_weights, f, indent=4)

    print("\n===========================================================")
    print(f"SUCCESS: Updated {updated_count} track profiles in {OUTPUT_PATH}")
    print("===========================================================")


if __name__ == "__main__":
    run_optimization()
