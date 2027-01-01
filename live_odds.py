"""Current odds, typed or pasted, and a race's value worked out again from them.

Nothing here calls Gemini or changes a rating. Win chances and fair odds stay as analyzed
(unless a horse is scratched); only the price they are compared with changes.
"""

import copy
import re

from handicapping_engine import (
    compute_field_probabilities_and_value,
    generate_value_wagers,
    parse_odds_to_decimal,
)

_FRACTION = r"(?<![\d.])\d+(?:\.\d+)?\s?[-/]\s?\d+(?![\d/])"
_PRICE_RE = re.compile(rf"{_FRACTION}|\$\d+(?:\.\d+)?|\bEV(?:ENS?|N|S)\b|\bSCR(?:ATCHED)?\b", re.IGNORECASE)
_NUMBER_RE = re.compile(r"(?<![\d.$/-])\d{1,3}(?:\.\d+)?(?![\d/.-])")
_PAIR_RE = re.compile(
    rf"^#?(\d{{1,2}}[A-Z]?)\s*(?:[:=]\s*|\s)\s*({_PRICE_RE.pattern}|\d+(?:\.\d+)?)$", re.IGNORECASE
)
SCRATCHED = "SCR"


def _clean_price(token, to_one):
  """One price in the card's own style, SCRATCHED, or "" if it isn't a price."""
  token = re.sub(r"\s", "", token).upper().replace("/", "-")
  if token.startswith("SCR"):
    return SCRATCHED
  if token.startswith("EV"):
    return "EVEN"
  if re.fullmatch(r"\d+(?:\.\d+)?", token):
    # US boards show 8 for 8-1. Elsewhere 8 is the whole return on a $1 bet.
    token = f"{token}-1" if to_one else f"${token}"
  return token if parse_odds_to_decimal(token) else ""


def _name_pattern(name):
  name = re.sub(r"\s*\([A-Z]{2,3}\)\s*$", "", name.strip())
  words = [r"['’`]?".join(re.escape(c) for c in re.sub(r"['’`]", "", w)) for w in name.split()]
  return re.compile(r"(?<!\w)" + r"\s+".join(words) + r"['’`]?(?!\w)", re.IGNORECASE) if words else None


def read_odds(text, race, to_one=True):
  """
  Reads "1 5-2, 2 8-1" or an odds board pasted with the horses' names.
  Returns ({program number: price}, [what couldn't be read]).
  """
  runners = (race.get("all_contenders") or []) + (race.get("late_scratches") or [])
  morning_line = {str(h["number"]).upper(): h.get("ml_odds") for h in runners}
  found, problems = {}, []

  places = []
  for h in runners:
    pattern = _name_pattern(str(h.get("name", "")))
    m = pattern.search(text) if pattern else None
    if m:
      places.append((m.start(), m.end(), str(h["number"]).upper(), h["name"]))
  places.sort()

  if places:
    for i, (_, end, num, name) in enumerate(places):
      after = text[end: places[i + 1][0] if i + 1 < len(places) else len(text)]
      prices = [_clean_price(t, to_one) for t in _PRICE_RE.findall(after)]
      if SCRATCHED in prices:
        prices = [SCRATCHED]
      elif not prices:
        numbers = _NUMBER_RE.findall(after)
        decimals = [n for n in numbers if "." in n]
        if i + 1 < len(places) and not decimals:
          numbers = numbers[:-1] if len(numbers) > 1 else numbers  # the next horse's number
        prices = [_clean_price(n, to_one) for n in (decimals[:1] or numbers)]
      if len(prices) == 2:  # a board showing the morning line next to the current odds
        ml = parse_odds_to_decimal(morning_line[num])
        others = [p for p in prices if parse_odds_to_decimal(p) != ml]
        prices = others if len(others) == 1 else prices if others else prices[:1]
      if len(prices) == 1 and prices[0]:
        found[num] = prices[0]
      else:
        problems.append(f"#{num} {name}")
    return found, problems

  for part in re.split(r"[,;\n]", text):
    part = part.strip()
    if not part:
      continue
    m = _PAIR_RE.match(part)
    num = m.group(1).upper() if m else ""
    price = _clean_price(m.group(2), to_one) if m else ""
    if num in morning_line and price:
      found[num] = price
    else:
      problems.append(part[:40])
  return found, problems


def _rewrite_note(horse):
  """Swaps the value and price at the ends of the tag list that closes each horse's note."""
  note, mark, tags = str(horse.get("reason", "")).rpartition(" | <i>")
  if not mark:
    return
  tags = [
      t for t in tags.removesuffix("</i>").split(" • ")
      if not re.match(r"(?:💎|⚠️ -?\d)", t) and not re.match(r"Win \d+% \|", t)
  ]
  if horse.get("value_tag") and horse["value_tag"] != "Fair Price":
    tags.insert(0, horse["value_tag"])
  price = f"Win {horse['win_prob']:.0f}% | Fair {horse['fair_odds']}"
  if horse.get("live_odds"):
    price += f" vs now {horse['live_odds']}"
  if horse.get("ml_odds"):
    price += f" (ML {horse['ml_odds']})" if horse.get("live_odds") else f" vs ML {horse['ml_odds']}"
  horse["reason"] = f"{note} | <i>{' • '.join(tags + [price])}</i>"


def update_race(race, odds, at=""):
  """A copy of the race with its value and bets worked out from `odds`. {} goes back to the morning line."""
  if (race.get("raw_features_dump") or {}).get("missing_runners"):
    raise ValueError("Some runners in this race weren't rated, so it has no fair odds to compare.")
  race = copy.deepcopy(race)
  field = race["all_contenders"] + race.pop("late_scratches", [])
  for h in field:
    h.pop("live_odds", None)
    price = odds.get(str(h["number"]).upper())
    if price and price != SCRATCHED:
      h["live_odds"] = price
  out = [h for h in field if odds.get(str(h["number"]).upper()) == SCRATCHED]
  field = sorted((h for h in field if h not in out), key=lambda h: float(h["rating"]), reverse=True)
  if len(field) < 2:
    raise ValueError("Fewer than two horses are left in this race.")
  if out:
    race["late_scratches"] = out

  field, race["value_summary"] = compute_field_probabilities_and_value(field)
  gap = round(float(field[0]["rating"]) - float(field[1]["rating"]), 1)
  lock = float(field[0]["rating"]) >= 90.0 and gap >= (7.0 if race.get("is_sloppy_or_ott") else 5.0)
  race.update(rating_gap=gap, has_solo_lock=lock, has_best_bet=gap >= 3.0 and not lock)
  for i, h in enumerate(field):
    h["is_solo_lock"], h["is_best_bet"] = i == 0 and lock, i == 0 and race["has_best_bet"]
    _rewrite_note(h)
  race["all_contenders"], race["selections"] = field, field[:5]
  danger = str((race.get("danger_horse") or {}).get("number", ""))
  race["danger_horse"] = next((h for h in field if str(h["number"]) == danger), {})
  race["live_odds_at"] = at if odds else ""
  race["exotic_strategy"] = generate_value_wagers(race, is_sloppy_or_ott=race.get("is_sloppy_or_ott", False))
  race["strategy"] = re.sub(r"<[^>]+>", " ", race["exotic_strategy"]).replace("  ", " ").strip()
  return race
