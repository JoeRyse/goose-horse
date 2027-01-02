"""Puts two analyses of the same card side by side: who each picks, at what odds, and what each costs."""

from handicapping_engine import runner_key


def _picks(race, count=3):
  return (race.get("all_contenders") or race.get("selections") or [])[:count] if race else []


def _label(horse):
  return f"#{horse.get('number')} {horse.get('name', '')} ({horse.get('ml_odds') or 'no odds'})"


def compare(current, new, names=("Current", "New")):
  """Rows for each race, plus each setup's usage, from two finished cards. `names` heads the columns."""
  first, second = names
  new_races = {r["number"]: r for r in new["races"]}
  old_races = {r["number"]: r for r in current["races"]}
  rows = []
  for number in sorted(set(old_races) | set(new_races)):
    a, b = _picks(old_races.get(number)), _picks(new_races.get(number))
    keys = [{runner_key(h.get("name")) for h in side} for side in (a, b)]
    rows.append({
        "Race": number,
        f"{first} top pick": _label(a[0]) if a else "not rated",
        f"{second} top pick": _label(b[0]) if b else "not rated",
        f"{first} top 3": "-".join(str(h.get("number")) for h in a),
        f"{second} top 3": "-".join(str(h.get("number")) for h in b),
        "Same top pick": bool(a and b) and runner_key(a[0].get("name")) == runner_key(b[0].get("name")),
        "Top 3 in common": len(keys[0] & keys[1]),
    })
  return {"names": list(names), "rows": rows, "usage": [c["meta"].get("gemini_usage") for c in (current, new)], "new_card": new}


def headline(comparison):
  rows = comparison["rows"]
  first, second = comparison.get("names", ("Current", "New"))
  both = [r for r in rows if "not rated" not in (r[f"{first} top pick"], r[f"{second} top pick"])]
  text = (
      f"Same top pick in {sum(r['Same top pick'] for r in both)} of {len(both)} races."
      f" Same three horses in the exacta box in {sum(r['Top 3 in common'] == 3 for r in both)}."
  )
  costs = [(u or {}).get("cost") for u in comparison["usage"]]
  if None not in costs:
    text += f" Cost: {first} \\${costs[0]:.2f}, {second} \\${costs[1]:.2f}."
  return text


def show(st, comparison):
  """Draws the comparison, if this card has one."""
  if not comparison:
    return
  first, second = comparison.get("names", ("Current", "New"))
  with st.expander(f"⚖️ {first} and {second}, side by side", expanded=True):
    st.markdown(headline(comparison))
    st.dataframe(comparison["rows"], hide_index=True)
    st.caption(f"The card below uses the picks in the {first} columns. Matching picks don't show which one wins more. Results do.")


def publishable(card):
  """The card without the comparison or what it cost, which don't belong on the public site."""
  if not card:
    return card
  meta = {k: v for k, v in card.get("meta", {}).items() if k != "gemini_usage"}
  return {**{k: v for k, v in card.items() if k != "comparison"}, "meta": meta}
