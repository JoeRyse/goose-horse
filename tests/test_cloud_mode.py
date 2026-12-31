"""Run with: python -m pytest tests/test_cloud_mode.py (or python tests/test_cloud_mode.py)"""
import ast
import json
import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import cloud_mode

CARD = {"meta": {"track": "Gosford", "date": "2026-12-30"}, "races": [{"number": 1, "selections": []}]}


def wait_until_finished():
  deadline = time.time() + 5
  while cloud_mode.job_running() and time.time() < deadline:
    time.sleep(0.01)


class CloudModeTest(unittest.TestCase):

  def test_analysis_only_talks_to_the_page_through_ui(self):
    # A direct st.* call inside analyze_card is silently lost in the cloud.
    with open(os.path.join(ROOT, "app2.py"), encoding="utf-8") as f:
      tree = ast.parse(f.read())
    func = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "analyze_card")
    used = {n.attr for n in ast.walk(func)
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "ui"}
    direct = [n.lineno for n in ast.walk(func) if isinstance(n, ast.Name) and n.id == "st"]
    self.assertEqual(direct, [])
    job = cloud_mode.Job("Gosford")
    self.assertEqual([name for name in used if not hasattr(job, name)], [])

  def test_finished_card_is_saved(self):
    def analyze(ui):
      ui.session_state.json_data = CARD
      ui.session_state.report_filename = "Gosford_2026-12-30.html"
      ui.session_state.data_ready = True

    with tempfile.TemporaryDirectory() as cards:
      self.assertTrue(cloud_mode.start_job(analyze, "Gosford", cards))
      wait_until_finished()
      with open(os.path.join(cards, "Gosford_2026-12-30.json"), encoding="utf-8") as f:
        self.assertEqual(json.load(f), CARD)

  def test_one_job_at_a_time_and_stop(self):
    def analyze(ui):
      while True:
        try:
          ui.progress(0.5, text="working")
          time.sleep(0.01)
        except Exception:  # as the real analysis does
          pass

    self.assertTrue(cloud_mode.start_job(analyze, "Gosford", ""))
    self.assertFalse(cloud_mode.start_job(analyze, "Randwick", ""))
    cloud_mode._current_job.stop_requested = True
    wait_until_finished()
    self.assertFalse(cloud_mode.job_running())

  def test_key_cleaning_and_diagnosis(self):
    self.assertEqual(cloud_mode.clean_key(' \u201cAQ.ab\u200b\ncd" '), "AQ.abcd")
    refused = "400 API key not valid. Please pass a valid API key."
    for key, expected in [("AQ." + "x" * 20, "cut off"), ("AQ." + "x" * 50, "looks complete"),
                          ("AIza" + "x" * 35, "older type"), ("yournewkey", "isn't a Gemini key")]:
      message = cloud_mode.key_problem(key, refused)
      self.assertIn(expected, message)
      self.assertNotIn(key, message)
    self.assertIsNone(cloud_mode.key_problem("AQ." + "x" * 50, None))
    self.assertIsNone(cloud_mode.key_problem("AQ." + "x" * 50, "503 timeout"))

  def test_errors_never_show_a_key(self):
    for key in ["AQ." + "Ab-8_x" * 8, "AIza" + "Sy-x_" * 7]:
      for error in [f'<HttpError 400 when requesting https://x/rest?version=v1beta&key={key} returned "bad">',
                    f"key {key} refused"]:
        shown = cloud_mode.hide_keys(error)
        self.assertNotIn(key[4:12], shown)
        self.assertIn("hidden", shown)
        job = cloud_mode.Job("Gosford")
        job.error(error)
        self.assertNotIn(key[4:12], job.messages[0][1])

  def test_card_check(self):
    self.assertEqual(cloud_mode.check_card(json.dumps(CARD)), CARD)
    bad_track = {**CARD, "meta": {"track": "../../evil", "date": "2026-12-30"}}
    for bad in ["not json", "[]", "{}", json.dumps(bad_track)]:
      with self.assertRaises(ValueError):
        cloud_mode.check_card(bad)


if __name__ == "__main__":
  unittest.main()
