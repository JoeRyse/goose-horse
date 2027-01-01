"""Run with: python -m pytest tests/test_surface_and_odds.py (or python tests/test_surface_and_odds.py)"""
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from handicapping_engine import (
    ALL_WEATHER, DIRT, TURF, compute_field_probabilities_and_value, generate_value_wagers, name_surface,
    non_turf_surfaces, read_us_race_headers, resolve_race_surface, scheduled_surface, set_distance_surface,
)
import live_odds


def track(name):
  with open(os.path.join(ROOT, "tracks", f"{name}.json"), encoding="utf-8") as f:
    return json.load(f)


def page(distance, rest=""):
  return f"{distance}      BELMONT PARK - Thursday, December 31, 2026      3+ CLM, $55000\n{rest}"


class SurfaceTest(unittest.TestCase):

  def test_program_headers(self):
    surfaces, day = read_us_race_headers([
        "Horses In Today", page("1 1/16 Mile(s)"), page("7 1/2 Furlongs Turf"),
        "CONTINUED FROM PREVIOUS PAGE - BELMONT PARK - Thursday, December 31, 2026, Race: 2", page("1M 70 Yards"),
    ])
    self.assertEqual(surfaces, {1: "", 2: TURF, 3: ""})
    self.assertEqual(str(day), "2026-12-31")

  def test_lost_count_claims_nothing(self):
    self.assertEqual(read_us_race_headers([
        page("6 Furlongs"), "CONTINUED FROM PREVIOUS PAGE - BELMONT PARK - Thursday, December 31, 2026, Race: 4",
    ]), ({}, None))

  def test_belmont_is_all_weather_this_winter_only(self):
    bel = track("belmont_park")
    self.assertEqual(non_turf_surfaces(bel), {DIRT, ALL_WEATHER})
    for day, surface in (("2026-12-06", ""), ("2026-12-10", ALL_WEATHER), ("2026-12-31", ALL_WEATHER), ("2027-05-01", "")):
      self.assertEqual(scheduled_surface(bel, day), surface, day)
    self.assertEqual(non_turf_surfaces(track("parx_racing")), {DIRT})
    self.assertEqual(non_turf_surfaces(track("fair_grounds")), set())
    self.assertEqual(non_turf_surfaces(track("woodbine")), {ALL_WEATHER})

  def test_race_surface(self):
    bel, parx = track("belmont_park"), track("parx_racing")
    self.assertEqual(resolve_race_surface("", ALL_WEATHER, [], 3, bel), ALL_WEATHER)
    self.assertEqual(resolve_race_surface("", DIRT, [3], 3, bel), ALL_WEATHER)
    self.assertEqual(resolve_race_surface("", DIRT, [3], 4, bel), DIRT)
    self.assertEqual(resolve_race_surface(TURF, DIRT, [], 3, bel), TURF)
    self.assertEqual(resolve_race_surface(TURF, DIRT, [], 3, bel, off_turf=True), ALL_WEATHER)
    self.assertEqual(resolve_race_surface(TURF, DIRT, [], 3, parx, off_turf=True), DIRT)

  def test_wrong_surface_is_replaced(self):
    for text in ("6 Furlongs Dirt", "6 Furlongs (Dirt)", "6 Furlongs Main Dirt Track", "6 Furlongs"):
      self.assertEqual(set_distance_surface(text, ALL_WEATHER), "6 Furlongs All Weather")
    self.assertEqual(name_surface("1 1/16 Miles Tapeta"), ALL_WEATHER)


def race(**extra):
  runners = [("1", "Aussie's Heir", 84.0, "5-2"), ("2", "Save A Prayer", 82.0, "8-1"), ("3", "Billal (GB)", 76.0, "2-1")]
  field = [{"number": n, "name": h, "rating": r, "ml_odds": ml} for n, h, r, ml in runners]
  field, summary = compute_field_probabilities_and_value(field)
  for h in field:
    h["reason"] = f"Good horse. | <i>{h['value_tag']} • Style: E • Win {h['win_prob']:.0f}% | Fair {h['fair_odds']} vs ML {h['ml_odds']}</i>"
  return {"number": 1, "all_contenders": field, "selections": field[:5], "danger_horse": field[1],
          "value_summary": summary, **extra}


class LiveOddsTest(unittest.TestCase):

  def test_typed(self):
    odds, unread = live_odds.read_odds("1 5-2, 2: 8/1\n#3 EVEN; 9 4-1, hello", race())
    self.assertEqual(odds, {"1": "5-2", "2": "8-1", "3": "EVEN"})
    self.assertEqual(unread, ["9 4-1", "hello"])

  def test_whole_numbers_follow_the_country(self):
    self.assertEqual(live_odds.read_odds("2 8", race())[0], {"2": "8-1"})
    self.assertEqual(live_odds.read_odds("2 8.50", race(), to_one=False)[0], {"2": "$8.50"})

  def test_pasted_board(self):
    board = "1\nAUSSIES HEIR\nF Pennington\n9/5\n2\nSave a Prayer\n12\n3\nBillal\nSCR"
    self.assertEqual(live_odds.read_odds(board, race()), ({"1": "9-5", "2": "12-1", "3": "SCR"}, []))

  def test_morning_line_next_to_current_odds(self):
    self.assertEqual(live_odds.read_odds("1 Aussie's Heir 5/2 9/5\n2 Save a Prayer 8/1 8/1", race())[0], {"1": "9-5", "2": "8-1"})

  def test_unclear_board_is_reported_not_guessed(self):
    odds, unread = live_odds.read_odds("1 Aussie's Heir 9/5 7/2 3/1", race())
    self.assertEqual((odds, unread), ({}, ["#1 Aussie's Heir"]))

  def test_update_uses_current_odds_and_keeps_ratings(self):
    before = race()
    frozen = json.dumps(before)
    after = live_odds.update_race(before, {"1": "4-5", "2": "12-1"}, at="1:05 PM")
    self.assertEqual(json.dumps(before), frozen)
    one, two, three = after["all_contenders"]
    self.assertEqual([h["rating"] for h in after["all_contenders"]], [84.0, 82.0, 76.0])
    self.assertEqual(one["win_prob"], before["all_contenders"][0]["win_prob"])
    self.assertLess(one["value_edge_pct"], 0)
    self.assertIn("OVERLAY", two["value_tag"])
    self.assertIsNone(three["value_edge_pct"])  # no current odds, so no value from the morning line
    self.assertTrue(one["reason"].endswith("vs now 4-5 (ML 5-2)</i>"))
    self.assertEqual(one["reason"].count("Win "), 1)
    self.assertIn("(Now 12-1 vs Fair", after["exotic_strategy"])
    self.assertNotIn("ML", after["exotic_strategy"])

  def test_going_back_restores_the_card(self):
    before = race()
    after = live_odds.update_race(live_odds.update_race(before, {"1": "4-5", "3": "SCR"}, at="1:05 PM"), {})
    self.assertEqual(after["all_contenders"][0]["reason"], before["all_contenders"][0]["reason"])
    self.assertEqual([h["value_edge_pct"] for h in after["all_contenders"]], [h["value_edge_pct"] for h in before["all_contenders"]])
    self.assertEqual(after["exotic_strategy"], generate_value_wagers(before))

  def test_scratch_shares_out_the_win_chance(self):
    after = live_odds.update_race(race(), {"1": "SCR", "2": "3-1", "3": "2-1"}, at="1:05 PM")
    self.assertEqual([h["number"] for h in after["all_contenders"]], ["2", "3"])
    self.assertAlmostEqual(sum(h["win_prob"] for h in after["all_contenders"]), 100, delta=0.2)

  def test_unrated_runners_get_no_value(self):
    with self.assertRaises(ValueError):
      live_odds.update_race(race(raw_features_dump={"missing_runners": ["#4 X"]}), {"1": "4-5"})


if __name__ == "__main__":
  unittest.main()
