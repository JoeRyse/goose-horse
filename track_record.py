"""Keeps a pre-race copy of every card and scores it against real results.

Each analysis writes one small file under logs/track_record/cards, stamped with the
time it finished and the version that made it. Results pasted into the app write one
file under logs/track_record/results. The scorecard reads only these files, so the
simulated rows in master_betting_history.db can never get in.

The cloud app loses its files when it restarts. If these two secrets are set, each file
is also saved to a private GitHub repository, and read back from there:
    TRACK_RECORD_REPO = "owner/name"
    TRACK_RECORD_TOKEN = "..."   # fine-grained, that repository only, Contents: read and write
"""

import base64
import collections
from datetime import datetime, timedelta, timezone
import io
import itertools
import json
import os
import random
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from zoneinfo import ZoneInfo

from handicapping_engine import parse_odds_to_decimal, runner_key

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RECORD_DIR = os.path.join(BASE_DIR, "logs", "track_record")
API = "https://api.github.com/repos/"
MIN_RACES = 300  # below this, luck swamps any real difference


# ==========================================
# SAVING
# ==========================================

def number_key(num):
    """Program number without entry or emergency letters: '1A' -> '1', '17e' -> '17'."""
    m = re.match(r"\s*#?\s*(\d{1,2})", str(num or ""))
    return str(int(m.group(1))) if m else ""


def race_starts(race_texts):
    """
    Start times (UTC, ISO) printed on programs that show each race's Eastern time, such as
    "Wednesday, December 30, 2026 ... 9:45pm ET". Races without one are left out.
    """
    starts, previous = {}, None
    for race in sorted(race_texts):
        head = race_texts[race][:2500]
        day = re.search(r"([A-Z][a-z]+ \d{1,2}, \d{4})", head)
        clock = re.search(r"\b(\d{1,2}:\d{2}\s?[ap]m) ET\b", head, re.IGNORECASE)
        if not (day and clock):
            continue
        try:
            start = datetime.strptime(
                f"{day.group(1)} {clock.group(1).replace(' ', '').upper()}", "%B %d, %Y %I:%M%p"
            ).replace(tzinfo=ZoneInfo("America/New_York"))
        except ValueError:
            continue
        # The printed date is the first race's, so later races can fall after midnight
        if previous and start < previous:
            start += timedelta(days=1)
        previous = start
        starts[race] = start.astimezone(timezone.utc).isoformat()
    return starts


def card_record(card, starts=None, now=None):
    """The parts of a finished card needed to score it later."""
    meta = card["meta"]
    races = []
    for race in card.get("races", []):
        dump = race.get("raw_features_dump") or {}
        number = int(number_key(race.get("number")) or 0)
        races.append({
            "race": number,
            "start": (starts or {}).get(number),
            "model": dump.get("model_used") or meta.get("ai_model", ""),
            "missing": dump.get("missing_runners") or [],
            "best_bet": bool(race.get("has_best_bet")),
            "solo_lock": bool(race.get("has_solo_lock")),
            "runners": [
                {"num": str(c.get("number", "")), "name": c.get("name", ""),
                 "rating": c.get("rating"), "ml": c.get("ml_odds", "")}
                for c in race.get("all_contenders") or race.get("selections", [])
            ],
        })
    return {
        "saved": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
        "date": meta["date"], "track": meta["track"],
        "version": meta.get("engine_version", ""), "races": races,
    }


def _file_name(date, track, stamp=""):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{date}_{track}{stamp}") + ".json"


def _request(path, token, method="GET", body=None):
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body else None)
    # Unredirected, so the key is never passed on to another site
    req.add_unredirected_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read()


def _upload(kind, name, text, repo, token):
    path = f"{repo}/contents/{kind}/{urllib.parse.quote(name)}"
    body = {"message": f"{kind}: {name}", "content": base64.b64encode(text.encode()).decode()}
    try:
        _request(path, token, "PUT", body)
    except urllib.error.HTTPError as err:
        if err.code != 422:
            raise
        # The file exists already: results pasted a second time replace the first
        body["sha"] = json.loads(_request(path, token))["sha"]
        _request(path, token, "PUT", body)


def _save(kind, name, record, repo, token):
    text = json.dumps(record, indent=1, ensure_ascii=False)
    folder = os.path.join(RECORD_DIR, kind)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
        f.write(text)
    if repo and token:
        _upload(kind, name, text, repo, token)


def _failure(err):
    # Only the kind of failure: the full text could contain the key
    return f"GitHub answered {err.code}" if isinstance(err, urllib.error.HTTPError) else type(err).__name__


def save_card(card, starts=None, repo="", token="", temporary=False):
    """Saves a finished card. Returns (ok, message) and never raises, so a card is never lost to it."""
    try:
        record = card_record(card, starts)
        stamp = "_" + re.sub(r"\D", "", record["saved"][:19])
        _save("cards", _file_name(record["date"], record["track"], stamp), record, repo, token)
    except Exception as err:
        return False, f"This card was not saved to your track record ({_failure(err)})."
    if temporary and not (repo and token):
        return False, "This card isn't in your track record: cloud saving isn't set up yet (see CLOUD.md)."
    return True, "Saved to your track record."


def results_record(track, date, parsed_races, raw_text=""):
    """Official results from the app's paste box, with payouts turned into $1 amounts."""
    races = []
    for r in parsed_races:
        finishers = r.get("finishers") or []
        exacta = r.get("exacta") or {}
        combo = [number_key(n) for n in str(exacta.get("combo", "")).split("/")]
        if len(combo) != 2 or not all(combo):
            combo = [number_key(f["number"]) for f in finishers[:2]]
        races.append({
            "race": int(r["race_number"]),
            "first_two": combo if len(combo) == 2 else [],
            "win_return": round(finishers[0].get("win", 0.0) / 2, 4) if finishers else 0.0,
            "exacta_return": round((exacta.get("payout") or 0.0) / (exacta.get("base") or 2.0), 4),
            "scratches": r.get("scratches") or "",
        })
    return {"date": date, "track": track, "races": races}


def save_results(track, date, parsed_races, repo="", token=""):
    """Saves pasted results, keeping races pasted earlier for the same card."""
    try:
        record = results_record(track, date, parsed_races)
        races = {}
        for earlier in load("results", repo, token):
            if _place(earlier["date"], earlier["track"]) == _place(date, track):
                races = {r["race"]: r for r in earlier["races"]}
        races.update({r["race"]: r for r in record["races"]})
        record["races"] = [races[n] for n in sorted(races)]
        _save("results", _file_name(date, track), record, repo, token)
    except Exception as err:
        return False, f"These results were not saved to your track record ({_failure(err)})."
    return True, ""


# ==========================================
# READING BACK
# ==========================================

def load(kind, repo="", token=""):
    """Every saved file of one kind ('cards' or 'results'), from this computer and GitHub."""
    found = {}
    folder = os.path.join(RECORD_DIR, kind)
    if repo and token:
        try:
            archive = zipfile.ZipFile(io.BytesIO(_request(f"{repo}/zipball", token)))
            for path in archive.namelist():
                parts = path.split("/")
                if len(parts) == 3 and parts[1] == kind and path.endswith(".json"):
                    found[parts[2]] = json.loads(archive.read(path))
        except urllib.error.HTTPError as err:
            if err.code not in (404, 409):  # a new repository is empty
                raise
    if os.path.isdir(folder):
        for name in os.listdir(folder):
            if name.endswith(".json"):
                with open(os.path.join(folder, name), encoding="utf-8") as f:
                    found.setdefault(name, json.load(f))
    return list(found.values())


def _place(date, track):
    return date, re.sub(r"[^a-z0-9]", "", track.lower())


def waiting_for_results(cards, results):
    """Saved cards with at least one race that has no result yet."""
    done = {_place(r["date"], r["track"]) + (x["race"],) for r in results for x in r["races"]}
    waiting = {
        (c["track"], c["date"]) for c in cards
        if any(_place(c["date"], c["track"]) + (x["race"],) not in done for x in c["races"])
    }
    return [{"track": t, "date": d} for t, d in sorted(waiting)]


# ==========================================
# SCORING AGAINST PASTED RESULTS
# ==========================================


def _box(numbers, scratched, first_two, payout):
    """(cost, return) of a $1 exacta box. Combinations with a scratched horse are refunded."""
    live = [n for n in dict.fromkeys(numbers) if n and n not in scratched]
    combos = list(itertools.permutations(live, 2))
    return len(combos), payout if tuple(first_two) in combos else 0.0


def score_cards(cards, results):
    """
    One row per race with both a card and a pasted result. Uses the last card each version
    saved before the start. Returns (rows, skipped).
    """
    official = {}
    for res in results:
        for r in res["races"]:
            official[_place(res["date"], res["track"]) + (r["race"],)] = r
    rows, skipped, seen = [], collections.Counter(), set()
    for card in sorted(cards, key=lambda c: c["saved"], reverse=True):
        for race in card["races"]:
            place = _place(card["date"], card["track"]) + (race["race"],)
            res = official.get(place)
            who = f"{card['version'] or 'untagged'} ({race['model']})"
            if not res:
                skipped["no results entered yet"] += 1
                continue
            if race["start"] and card["saved"] >= race["start"]:
                skipped["saved after the start"] += 1
                continue
            if (place, who) in seen:
                continue
            seen.add((place, who))
            if race["missing"]:
                skipped["app said PASS, field incomplete"] += 1
                continue
            if len(res["first_two"]) != 2 or not res["win_return"] or not res["exacta_return"]:
                skipped["result has no win or exacta payout"] += 1
                continue

            names = re.sub(r"[^a-z0-9]", "", res["scratches"].lower())
            scratched = {
                number_key(r["num"]) for r in race["runners"]
                if len(runner_key(r["name"])) >= 4 and runner_key(r["name"]) in names
            }
            picks = [number_key(r["num"]) for r in race["runners"]]
            priced = [(parse_odds_to_decimal(r["ml"]), number_key(r["num"])) for r in race["runners"]]
            favorites = [n for _, n in sorted((p for p in priced if p[0]), key=lambda p: (p[0], int(p[1] or 99)))]
            if len(picks) < 3 or len(favorites) < 3:
                skipped["fewer than three rated horses with odds"] += 1
                continue
            row = {"version": who, "meeting": place[:2], "start_known": bool(race["start"]), "bets": {}}
            for label, order in (("picks", picks), ("favorites", favorites)):
                bet = 0 if order[0] in scratched else 1
                row["bets"][label, "Win"] = (bet, res["win_return"] if bet and order[0] == res["first_two"][0] else 0.0)
                for size in (2, 3):
                    row["bets"][label, f"Exacta box, top {size}"] = _box(
                        order[:size], scratched, res["first_two"], res["exacta_return"]
                    )
            rows.append(row)
    return rows, skipped


def roi_range(rows, bet, rounds=2000):
    """95% range for return per $1, resampling whole meetings. None with under 5 meetings."""
    groups = collections.defaultdict(lambda: [0, 0.0])
    for row in rows:
        cost, ret = row["bets"][bet]
        groups[row["meeting"]][0] += cost
        groups[row["meeting"]][1] += ret
    groups, rng, out = list(groups.values()), random.Random(1), []
    if len(groups) < 5:
        return None
    for _ in range(rounds):
        sample = rng.choices(groups, k=len(groups))
        cost = sum(g[0] for g in sample)
        if cost:
            out.append(sum(g[1] for g in sample) / cost - 1)
    out.sort()
    return out[int(len(out) * 0.025)], out[int(len(out) * 0.975)]


def summarize(rows):
    """Table rows, by version and bet: the app's picks next to the same bet on the favorites."""
    versions = collections.defaultdict(list)
    for row in rows:
        versions[row["version"]].append(row)
    if len(versions) > 1:
        versions["All versions"] = rows
    table = []
    for version, group in versions.items():
        for bet in ("Win", "Exacta box, top 2", "Exacta box, top 3"):
            line = {"Version": version, "Bet": bet, "Races": len(group)}
            for label, title in (("picks", "Your picks"), ("favorites", "Favorites")):
                placed = [r["bets"][label, bet] for r in group if r["bets"][label, bet][0]]
                cost = sum(c for c, _ in placed)
                line[f"{title}: hits"] = f"{sum(1 for _, w in placed if w)} of {len(placed)}"
                line[f"{title}: return"] = f"{sum(w for _, w in placed) / cost - 1:+.0%}" if cost else "none"
            span = roi_range(group, ("picks", bet))
            line["Likely range"] = f"{span[0]:+.0%} to {span[1]:+.0%}" if span else "too few meetings"
            table.append(line)
    return table
