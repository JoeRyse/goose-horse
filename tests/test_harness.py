"""Run with: python -m pytest tests/test_harness.py (or python tests/test_harness.py)"""
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from handicapping_engine import (
    calculate_composite_rating, choose_system_file, harness_post_adjustment, harness_race_pages, read_harness_entries,
    read_harness_program,
)


def track(name):
  with open(os.path.join(ROOT, "tracks", f"{name}.json"), encoding="utf-8") as f:
    return json.load(f)


ENTRIES = (
    "WOODBINE MOHAWK PARK(H)\n1st: 1 Mile Trot, Purse $16026\n4:00pm\nWINNERS OVER $10,000 LIFETIME\n"
    " 1\nCheers Hanover (7-2)\nGeo. Napolitano\nRon Burke\n 2\nDk (Nz) Flyer (9-1) Mark Herschberger\nPat Lachance\n"
    "2nd: 1 Mile Pace, Purse $8026\n4:22pm\n$20,000\n 1\nFun Munky (EVEN)\nA Driver\nA Trainer\n 1A\nMax (15-1)\nB Driver\nB Trainer\n"
)
RACE = "1 MILE {}          WOODBINE MOHAWK PARK - Thursday Evening December 31, 2026       PURSE $16026\n"
CONTINUED = "CONTINUED FROM PREVIOUS PAGE - WOODBINE MOHAWK PARK - Thursday, December 31, 2026, Race: {}\n"
PILLARS = {k: 80 for k in (
    "speed_score", "class_score", "pace_fit_score", "form_cycle_score", "surface_distance_score",
    "connections_score", "ai_holistic_score")}


class ReadingTest(unittest.TestCase):

  def test_entries(self):
    races = read_harness_entries(["Horses In Today", ENTRIES])
    self.assertEqual([(r["distance"], r["gait"]) for r in races.values()], [("1 Mile", "Trot"), ("1 Mile", "Pace")])
    self.assertEqual([(h["number"], h["name"], h["morning_line_odds"]) for h in races[1]["runners"]],
                     [("1", "Cheers Hanover", "7-2"), ("2", "Dk (Nz) Flyer", "9-1")])
    self.assertEqual([h["number"] for h in races[2]["runners"]], ["1", "1A"])

  def test_unread_runner_claims_nothing(self):
    self.assertEqual(read_harness_entries([ENTRIES.replace("Max (15-1)", "Max")]), {})

  def test_race_pages(self):
    pages = ["Horses In Today", ENTRIES, RACE.format("TROT"), RACE.format("PACE"), CONTINUED.format(2), ""]
    self.assertEqual(harness_race_pages(pages), {1: [2], 2: [3, 4]})
    pages[4] = CONTINUED.format(3)
    self.assertEqual(harness_race_pages(pages), {})

  def test_not_a_harness_program(self):
    self.assertEqual(read_harness_program(b"not a pdf"), {})


class RulesTest(unittest.TestCase):

  def test_rules_file(self):
    for region in ("USA", "Canada", "Australia", "Europe"):
      self.assertEqual(choose_system_file("Harness", region), "system_harness.md")
    self.assertEqual(choose_system_file("Thoroughbred", "USA"), "system_usa.md")
    self.assertEqual(choose_system_file("Thoroughbred", "New Zealand"), "system_aus.md")
    self.assertEqual(choose_system_file("Thoroughbred", "Europe"), "system_uk.md")
    self.assertEqual(choose_system_file("Thoroughbred", "Other", "Ascot Uk"), "system_uk.md")
    self.assertEqual(choose_system_file("Thoroughbred", "USA", "Laurel Park"), "system_usa.md")


class PostTest(unittest.TestCase):

  def rate(self, post, name="woodbine_mohawk", dist="1 Mile Pace", cond="Fast"):
    return calculate_composite_rating(
        dict(PILLARS, running_style="E"), barrier_num=post, race_dist=dist, race_surf=dist.split()[-1],
        track_cond=cond, track_profile=track(name))

  def test_measured_posts_move_the_rating(self):
    self.assertGreater(self.rate("6")[0], self.rate("1")[0])
    self.assertGreater(self.rate("1")[0], self.rate("10")[0])
    self.assertNotIn("harness_post", self.rate("4")[1])  # post 4 is average at Mohawk

  def test_gaits_use_their_own_figures(self):
    profile = track("woodbine_mohawk")
    self.assertLess(harness_post_adjustment(10, "pace", profile), harness_post_adjustment(10, "trot", profile))

  def test_no_effect_without_figures(self):
    self.assertEqual(self.rate("8", "yonkers_raceway"), self.rate("1", "yonkers_raceway"))
    self.assertEqual(harness_post_adjustment(0, "pace", track("woodbine_mohawk")), 0)
    self.assertEqual(harness_post_adjustment(14, "pace", track("woodbine_mohawk")), 0)

  def test_thoroughbred_mud_bonus_is_not_used(self):
    self.assertEqual(self.rate("2", cond="Sloppy"), self.rate("2"))

  def test_profiles_are_consistent(self):
    for name in os.listdir(os.path.join(ROOT, "tracks")):
      stats = track(name[:-5]).get("post_stats", {})
      for gait in ("pace", "trot", "all"):
        if gait in stats:
          self.assertEqual(len(stats[gait]["starts"]), len(stats[gait]["wins"]), name)
          self.assertTrue(all(w <= s for w, s in zip(stats[gait]["wins"], stats[gait]["starts"])), name)


if __name__ == "__main__":
  unittest.main()
