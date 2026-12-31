#!/usr/bin/env python3
"""
Scores saved picks against Betfair's published Australian and NZ results, one line per
app version, so a change to app2.py can be judged on races it had not seen.

Only the last pick saved before the race started counts. $1 win bets at Betfair starting price,
before commission. Betfair publishes each month's file early in the following month.
Reads the database, never writes to it.

usage: python agents/scorecard.py [--since 2026-12-26]
"""
import argparse
import collections
import csv
import json
import os
import random
import re
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
import sys
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import track_record  # noqa: E402

DB_PATH = os.path.join(ROOT, "logs", "master_betting_history.db")
CACHE_DIR = os.path.join(ROOT, "scratch", "betfair")  # git-ignored
RESULTS_URL = "https://betfair-datascientists.github.io/data/assets/ANZ_Thoroughbreds_{}.csv"
MIN_RACES = 300  # below this, luck swamps any real difference between versions


def key(name):
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\([^)]*\)", "", (name or "").lower()))


def load_picks(db_path, since):
    """Every save of each race as (date, version, row), newest first."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    picks = []
    for row in conn.execute(
        "SELECT * FROM predictions WHERE raw_features IS NOT NULL AND date >= ? ORDER BY timestamp, id", (since,)
    ):
        r = dict(row)
        version = r.get("engine_version") or f"untagged ({r.get('ai_model') or 'unknown model'})"
        if r.get("engine_version"):
            version = f"{version} ({r.get('ai_model')})"
        picks.append((r["date"], version, r))
    conn.close()
    for card in track_record.load("cards"):
        for race in card["races"]:
            row = {f"p{i}_name": "" for i in (1, 2, 3, 4)}
            row.update({f"p{i}_name": h["name"] for i, h in enumerate(race["runners"][:4], 1)})
            row.update(timestamp=card["saved"], missing_runners=json.dumps(race["missing"]))
            if card["date"] >= since:
                picks.append((card["date"], f"{card['version']} ({race['model']})", row))
    return sorted(picks, key=lambda p: p[2]["timestamp"].replace("T", " "), reverse=True)


def month_file(month):
    """Path to one month's results, downloading it once. None when not published yet."""
    path = os.path.join(CACHE_DIR, f"{month}.csv")
    if not os.path.exists(path):
        try:
            with urllib.request.urlopen(RESULTS_URL.format(month), timeout=60) as resp:
                body = resp.read()
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return None
            raise
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(path, "wb") as f:
            f.write(body)
    return path


def load_results(paths):
    races, by_horse = {}, collections.defaultdict(set)
    for path in paths:
        with open(path, encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                k = (r["LOCAL_MEETING_DATE"], r["TRACK"], r["RACE_NO"])
                off = datetime.fromisoformat(f"{k[0]} {(r['ACTUAL_OFF_TIME'] or r['SCHEDULED_RACE_TIME'])[:8]}")
                race = races.setdefault(k, {"off": off.replace(tzinfo=ZoneInfo("Australia/Melbourne")), "horses": {}})
                try:
                    price = float(r["WIN_BSP"])
                except ValueError:
                    continue
                if price > 1 and r["WIN_RESULT"] in ("WINNER", "LOSER"):
                    race["horses"][key(r["SELECTION_NAME"])] = (r["WIN_RESULT"] == "WINNER", price)
                    by_horse[key(r["SELECTION_NAME"])].add(k)
    return races, by_horse


def score(picks, races, by_horse):
    """Matches picks to races by horse name (two or more must agree) and settles them."""
    bets, skipped, seen = [], collections.Counter(), set()
    for date, version, r in picks:
        names = [key(r[f"p{i}_name"]) for i in (1, 2, 3, 4) if key(r[f"p{i}_name"])]
        day = datetime.fromisoformat(date)
        near = {(day + timedelta(d)).strftime("%Y-%m-%d") for d in (-1, 0, 1, 2)}
        hits = collections.Counter(k for n in names for k in by_horse.get(n, ()) if k[0] in near)
        if not hits or hits.most_common(1)[0][1] < 2:
            skipped["no matching result"] += 1
            continue
        race_key = hits.most_common(1)[0][0]
        horses = races[race_key]["horses"]
        winners = sum(won for won, _ in horses.values())
        if not winners or names[0] not in horses:
            skipped["top pick scratched or no winner listed"] += 1
        elif datetime.fromisoformat(r["timestamp"]).replace(tzinfo=timezone.utc) >= races[race_key]["off"]:
            skipped["saved after the start"] += 1
        elif (race_key, version) in seen:
            skipped["earlier save of the same race"] += 1
        else:
            seen.add((race_key, version))
            won, price = horses[names[0]]
            fav_won, fav_price = min(horses.values(), key=lambda h: h[1])
            bets.append({
                "version": version,
                "meeting": race_key[:2],
                "won": won,
                "ret": price / winners if won else 0.0,
                "fav_won": fav_won,
                "fav_ret": fav_price / winners if fav_won else 0.0,
                "top4": any(horses.get(n, (False,))[0] for n in names),
                "incomplete": bool(json.loads(r.get("missing_runners") or "[]")),
            })
    return bets, skipped


def roi_range(bets, rounds=2000):
    """95% range for ROI, resampling whole meetings."""
    groups = collections.defaultdict(list)
    for b in bets:
        groups[b["meeting"]].append(b["ret"])
    groups, rng, out = list(groups.values()), random.Random(1), []
    for _ in range(rounds):
        sample = [x for g in rng.choices(groups, k=len(groups)) for x in g]
        out.append(sum(sample) / len(sample) - 1)
    out.sort()
    return out[int(rounds * 0.025)], out[int(rounds * 0.975)]


def report(bets):
    print(f"{'version':40}{'races':>6}{'win%':>7}{'top4%':>7}{'ROI':>7}  {'likely range':14}{'fav win%':>9}{'fav ROI':>8}")
    groups = collections.defaultdict(list)
    for b in bets:
        groups[b["version"]].append(b)
    for version, rows in list(groups.items()) + ([("ALL", bets)] if bets else []):
        n = len(rows)
        mean = lambda f: sum(b[f] for b in rows) / n  # noqa: E731
        lo, hi = roi_range(rows)
        note = "  too few races to judge" if n < MIN_RACES else ""
        missed = sum(b["incomplete"] for b in rows)
        note += f"  ({missed} with unrated runners)" if missed else ""
        print(f"{version[:39]:40}{n:6}{mean('won'):7.1%}{mean('top4'):7.1%}{mean('ret') - 1:+7.1%}  "
              f"{f'{lo:+.0%} to {hi:+.0%}':14}{mean('fav_won'):9.1%}{mean('fav_ret') - 1:+8.1%}{note}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", default="2026-07-30", help="first race date to include")
    ap.add_argument("--db", default=DB_PATH)
    args = ap.parse_args()
    picks = load_picks(args.db, args.since)
    months = sorted({
        (datetime.fromisoformat(k[0]) + timedelta(d)).strftime("%Y_%m") for k in picks for d in (0, 1)
    })
    paths = {m: month_file(m) for m in months}
    waiting = [m.replace("_", "-") for m, p in paths.items() if not p]
    if waiting:
        print("Results not published yet for:", ", ".join(waiting))
    bets, skipped = score(picks, *load_results([p for p in paths.values() if p]))
    report(bets)
    print("Not counted:", ", ".join(f"{n} {why}" for why, n in skipped.items()) or "none")


if __name__ == "__main__":
    main()
