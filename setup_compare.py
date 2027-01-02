"""Puts two analyses of the same card side by side: who each picks, at what odds, and what each costs."""

from handicapping_engine import runner_key


def _picks(race, count=3):
  return (race.get("all_contenders") or race.get("selections") or [])[:count] if race else []


def _label(horse):
  return f"#{horse.get('number')} {horse.get('name', '')} ({horse.get('ml_odds') or 'no odds'})"


def compare(current, new):
  """Rows for each race, plus each setup's usage. Both arguments are finished cards."""
  new_races = {r["number"]: r for r in new["races"]}
  old_races = {r["number"]: r for r in current["races"]}
  rows = []
  for number in sorted(set(old_races) | set(new_races)):
    a, b = _picks(old_races.get(number)), _picks(new_races.get(number))
    names = [{runner_key(h.get("name")) for h in side} for side in (a, b)]
    rows.append({
        "Race": number,
        "Current top pick": _label(a[0]) if a else "not rated",
        "New top pick": _label(b[0]) if b else "not rated",
        "Current top 3": "-".join(str(h.get("number")) for h in a),
        "New top 3": "-".join(str(h.get("number")) for h in b),
        "Same top pick": bool(a and b) and runner_key(a[0].get("name")) == runner_key(b[0].get("name")),
        "Top 3 in common": len(names[0] & names[1]),
    })
  return {"rows": rows, "usage": [c["meta"].get("gemini_usage") for c in (current, new)], "new_card": new}


def headline(comparison):
  rows = comparison["rows"]
  both = [r for r in rows if "not rated" not in (r["Current top pick"], r["New top pick"])]
  text = (
      f"Same top pick in {sum(r['Same top pick'] for r in both)} of {len(both)} races."
      f" Same three horses in the exacta box in {sum(r['Top 3 in common'] == 3 for r in both)}."
  )
  costs = [(u or {}).get("cost") for u in comparison["usage"]]
  if None not in costs:
    text += f" Cost: \\${costs[0]:.2f} with the current setup, \\${costs[1]:.2f} with the new one."
  return text


def show(st, comparison):
  """Draws the comparison, if this card has one."""
  if not comparison:
    return
  with st.expander("⚖️ Current setup and new setup, side by side", expanded=True):
    st.markdown(headline(comparison))
    st.dataframe(comparison["rows"], hide_index=True)
    st.caption("The card below uses the current setup's picks. Matching picks don't show which setup wins more. Results do.")


def publishable(card):
  """The card without the comparison or what it cost, which don't belong on the public site."""
  if not card:
    return card
  meta = {k: v for k, v in card.get("meta", {}).items() if k != "gemini_usage"}
  return {**{k: v for k, v in card.items() if k != "comparison"}, "meta": meta}
