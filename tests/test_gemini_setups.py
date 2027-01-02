"""Both Gemini setups, run through the real page with a stand-in for Gemini. No key or network needed."""
import json
import os
import re
import sys
import importlib.util
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import gemini_api
import setup_compare


def reply(text="[]", tier="standard", **usage):
  usage = usage or {"promptTokenCount": 1000, "candidatesTokenCount": 100, "thoughtsTokenCount": 300}
  return {"candidates": [{"content": {"parts": [{"text": text}]}}], "usageMetadata": usage}, tier


class Google:
  """Records requests, and answers Flex ones with `flex_error` if given."""

  def __init__(self, flex_error=None):
    self.flex_error, self.tiers = flex_error, []

  def __call__(self, model, body, key, timeout):
    tier = body.get("serviceTier", "standard")
    self.tiers.append(tier)
    if tier == "flex" and self.flex_error:
      raise self.flex_error
    return reply(tier=tier)


class FlexTest(unittest.TestCase):

  def ask(self, google, meter):
    return gemini_api.generate("gemini-4-hydrogen", ["hi"], "key", meter, post=google)

  def test_flex_is_half_price_and_thinking_is_billed(self):
    meter = gemini_api.Meter()
    self.ask(Google(), meter)
    self.assertEqual(meter.summary()["output_tokens"], 400)
    self.assertAlmostEqual(meter.summary()["cost"], (1000 * 1.5 + 400 * 7.5) / 1e6 / 2, places=4)

  def test_falls_back_to_the_standard_rate_then_stops_trying_flex(self):
    for error in (
        gemini_api.GeminiError("503 full", 503), gemini_api.GeminiError("No answer"),
        gemini_api.GeminiError("400 Flex API is not supported for model", 400),
    ):
      google, meter = Google(error), gemini_api.Meter()
      for _ in range(3):
        self.ask(google, meter)
      self.assertEqual(google.tiers, ["flex", "standard", "flex", "standard", "standard"])
      self.assertEqual(meter.summary()["flex_calls"], 0)

  def test_a_bad_key_is_not_paid_for_twice(self):
    google = Google(gemini_api.GeminiError("400 API key not valid", 400))
    with self.assertRaises(gemini_api.GeminiError):
      self.ask(google, gemini_api.Meter())
    self.assertEqual(google.tiers, ["flex"])

  def test_cache_reads_and_the_fee_from_january_12(self):
    call = {"model": "gemini-4-hydrogen", "input": 10000, "cached": 5000, "output": 0, "tier": "standard", "stored": True}
    before, after = (gemini_api.call_cost(call, gemini_api.date(2027, 1, d)) for d in (11, 12))
    self.assertAlmostEqual(before, (5000 + 250) * 1.5 / 1e6)
    self.assertAlmostEqual(after, (6250 + 250) * 1.5 / 1e6)
    self.assertAlmostEqual(gemini_api.call_cost({**call, "stored": False}, gemini_api.date(2027, 1, 12)), before)

  def test_helium_reads_pdf_text_and_opts_out_of_the_cache_fee(self):
    bodies = []
    pdf = {"mime_type": "application/pdf", "data": b"%PDF"}
    for model in (gemini_api.HYDROGEN, gemini_api.HELIUM):
      gemini_api.generate(model, ["hi", pdf], "key", gemini_api.Meter(),
                          post=lambda m, body, key, timeout: bodies.append(body) or reply())
    self.assertEqual([b["cacheControl"]["mode"] for b in bodies], ["OFF", "OFF"])
    hydrogen, helium = (b["contents"][0]["parts"] for b in bodies)
    self.assertNotIn("documentMetadata", hydrogen[1])
    self.assertEqual(helium[1]["documentMetadata"], {"contentLayers": ["PAGE_IMAGE", "PAGE_TEXT"]})
    self.assertNotIn("documentMetadata", helium[0])

  def test_carries_on_at_half_price_if_the_cache_setting_is_refused(self):
    def post(model, body, key, timeout):
      if "cacheControl" in body:
        raise gemini_api.GeminiError("400 cache_control is not supported", 400)
      return reply(tier=body.get("serviceTier", "standard"))
    meter = gemini_api.Meter()
    gemini_api.generate(gemini_api.HELIUM, ["hi"], "key", meter, post=post)
    self.assertEqual(meter.summary()["flex_calls"], 1)
    self.assertTrue(meter.calls[0]["stored"])

  def test_unknown_price_is_not_guessed(self):
    meter = gemini_api.Meter()
    meter.add("gemini-9", 10, 10)
    self.assertIsNone(meter.summary()["cost"])


def program():
  """A two-race program in the US layout, with a cover page."""
  import fitz
  doc = fitz.open()
  for lines in (
      ["TEST PARK, Thursday, 12/31/26", "Horses In Today", "Alpha One - R1, #1", "Delta Four - R2, #1"],
      ["6 Furlongs TEST PARK - Thursday, December 31, 2026", "Race 1"] + ["ALPHA ONE BRAVO TWO CAROL THREE past races 88 91 76"] * 15,
      ["1 Mile TEST PARK - Thursday, December 31, 2026", "Race 2"] + ["DELTA FOUR ECHO FIVE FOXTROT SIX past races 70 84 81"] * 15,
  ):
    page = doc.new_page()
    for i, line in enumerate(lines):
      page.insert_text((40, 50 + 14 * i), line)
  return doc.tobytes()


NAMES = {1: ["Alpha One", "Bravo Two", "Carol Three"], 2: ["Delta Four", "Echo Five", "Foxtrot Six"]}


def rated(prompt, skip=()):
  if "past performance and race card data" in prompt:
    n = int(re.search(r"FOR RACE|for RACE (\d+)", prompt).group(1))
    return "RUNNERS: " + "; ".join(f"{i}|{h}" for i, h in enumerate(NAMES[n], 1)) + "\n" + " ".join(NAMES[n]) * 20
  n = int(re.search(r"(?:handicap|^\s*)\s*Race (\d+)", prompt, re.MULTILINE).group(1))
  only_missing = "left out these active runners" in prompt
  horses = [
      (i, h) for i, h in enumerate(NAMES[n], 1)
      if (h in prompt.split("Score ONLY")[0] if only_missing else h not in skip)
  ]
  scores = ("speed_score", "class_score", "pace_fit_score", "form_cycle_score", "surface_distance_score",
            "connections_score", "ai_holistic_score")
  return json.dumps([{
      "race_number": n, "distance_surface": "6 Furlongs Dirt", "track_condition": "Fast",
      "runners_on_card": "; ".join(f"{i}|{h}" for i, h in enumerate(NAMES[n], 1)),
      "contenders": [{"program_number": str(i), "barrier": str(i), "horse_name": h, "morning_line_odds": f"{i + 1}-1",
                      "handicapper_notes": "Note.", "features": {**{s: 90 - 4 * i for s in scores}, "running_style": "P"}}
                     for i, h in horses],
  }])


class PageTest(unittest.TestCase):

  def setUp(self):
    if importlib.util.find_spec("track_record"):  # never put these made-up cards in the real record
      saver = mock.patch("track_record.save_card", lambda *args, **kwargs: (True, ""))
      saver.start()
      self.addCleanup(saver.stop)
    # The page writes to these files, which are part of the repository
    for path in ("logs/master_betting_history.db", "temp/current_card.pdf"):
      path = os.path.join(ROOT, path)
      if os.path.exists(path):
        with open(path, "rb") as f:
          self.addCleanup(self.put_back, path, f.read())

  @staticmethod
  def put_back(path, content):
    with open(path, "wb") as f:
      f.write(content)

  def run_setup(self, label):
    from streamlit.testing.v1 import AppTest
    old, new = [], []

    class OldModel:
      def __init__(self, name, **kwargs):
        self.name = name

      def generate_content(self, payload):
        old.append(self.name)
        text = payload if isinstance(payload, str) else payload[0]
        return SimpleNamespace(text=rated(text), usage_metadata=SimpleNamespace(
            prompt_token_count=1000, total_token_count=1500, cached_content_token_count=0))

    def post(model, body, key, timeout):
      prompt = body["contents"][0]["parts"][0]["text"]
      new.append((model, body.get("serviceTier"), prompt))
      return reply(rated(prompt, skip=("Carol Three",)), body.get("serviceTier", "standard"))

    models = [{"id": m, "display_name": m, "input_token_limit": 1000000, "output_token_limit": 65536}
              for m in ("gemini-4-hydrogen", "gemini-3.8-flash")]
    env = {"EXACTA_LOCAL": "1", "GEMINI_API_KEY": "AQ." + "x" * 50}
    with mock.patch.dict(os.environ, env), \
         mock.patch("cloud_mode.IS_CLOUD", False), \
         mock.patch("google.generativeai.GenerativeModel", OldModel), \
         mock.patch("handicapping_engine.fetch_available_gemini_models", lambda key: (models, None)), \
         mock.patch("fresh_modules.drop_changed", lambda folder: set()), \
         mock.patch("gemini_api._post", post):
      page = AppTest.from_file(os.path.join(ROOT, "app2.py"), default_timeout=90).run()
      page.file_uploader[0].upload("card.pdf", program(), "application/pdf")
      page.run()
      page.radio(key="gemini_setup").set_value(label).run()
      page.button(key="analyze_card_btn").click().run()
    self.assertFalse(page.exception, page.exception)
    self.assertFalse([e.value for e in page.error])
    return page, old, new

  def test_current_setup_still_makes_two_calls_per_race(self):
    page, old, new = self.run_setup("Current: two calls per race")
    self.assertEqual(sorted(old), ["gemini-3.8-flash"] * 2 + ["gemini-4-hydrogen"] * 2)
    self.assertFalse(new)
    card = page.session_state.json_data
    self.assertEqual([len(r["all_contenders"]) for r in card["races"]], [3, 3])
    self.assertEqual(card["meta"]["gemini_usage"]["calls"], 4)

  def test_new_setup_uses_only_the_chosen_model_and_asks_again_for_a_missing_runner(self):
    page, old, new = self.run_setup("New: one call per race, costs less")
    self.assertFalse(old)
    self.assertEqual({(m, t) for m, t, _ in new}, {("gemini-4-hydrogen", "flex")})
    self.assertEqual(len(new), 3)  # one per race, and one for the runner the first reply left out
    first = next(p for _, _, p in new if "handicap Race 1 ONLY" in p)
    self.assertIn("ALPHA ONE", first)
    self.assertNotIn("DELTA FOUR", first)
    card = page.session_state.json_data
    self.assertEqual([r["number"] for r in card["races"]], [1, 2])
    self.assertEqual([len(r["all_contenders"]) for r in card["races"]], [3, 3])
    self.assertTrue(card["meta"]["engine_version"].endswith("-1call"))

  def test_comparison_keeps_the_current_picks_and_stays_off_the_public_site(self):
    page, old, new = self.run_setup("Compare both on this card")
    card = page.session_state.json_data
    self.assertEqual((len(old), len(new)), (4, 3))
    self.assertFalse(card["meta"]["engine_version"].endswith("-1call"))
    self.assertIn("Same top pick in 2 of 2 races", setup_compare.headline(card["comparison"]))
    public = json.dumps(setup_compare.publishable(card))
    self.assertNotIn("gemini_usage", public)
    self.assertNotIn("comparison", public)

  def test_hydrogen_and_helium_side_by_side(self):
    page, old, new = self.run_setup("Compare Hydrogen and Helium, one call each")
    self.assertFalse(old)
    self.assertEqual([m for m, _, _ in new], ["gemini-4-hydrogen"] * 3 + ["gemini-helium"] * 3)
    card = page.session_state.json_data
    self.assertEqual(card["meta"]["ai_model"], "gemini-4-hydrogen")
    self.assertIn("Helium top pick", card["comparison"]["rows"][0])
    self.assertRegex(setup_compare.headline(card["comparison"]), r"Hydrogen .*\d, Helium .*\d\.")


if __name__ == "__main__":
  unittest.main()
