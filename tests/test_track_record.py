"""Checks that cards are saved before the race and scored only against pasted results."""
import json
import os
import re
import sys
from datetime import datetime, timezone

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import track_record as t  # noqa: E402

START = "2026-12-31T04:30:00+00:00"


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(t, "RECORD_DIR", str(tmp_path))
    return tmp_path


def card(saved="2026-12-31T04:00:00+00:00", version="v1", missing=(), start=START, names="ABCD"):
    return {
        "saved": saved, "date": "2026-12-30", "track": "Sunshine Coast", "version": version,
        "races": [{"race": 2, "start": start, "model": "m", "missing": list(missing), "runners": [
            {"num": n, "name": f"Horse {c}", "ml": ml}
            for n, c, ml in zip(("9", "4", "7", "1"), names, ("5-1", "13 To 1", "2-1", "EVEN"))
        ]}],
    }


def result(exacta="4/7", payout=199.0, scratches="", win=18.0):
    return t.results_record("Sunshine Coast", "2026-12-30", [{
        "race_number": 2, "finishers": [{"number": "4", "win": win}, {"number": "7"}],
        "exacta": {"combo": exacta, "payout": payout, "base": 2.0}, "scratches": scratches,
    }])


def test_top_three_box_hit_and_favorites():
    rows, _ = t.score_cards([card()], [result()])
    bets = rows[0]["bets"]
    assert bets["picks", "Win"] == (1, 0.0)
    assert bets["picks", "Exacta box, top 2"] == (2, 0.0)
    assert bets["picks", "Exacta box, top 3"] == (6, 99.5)
    assert bets["favorites", "Exacta box, top 3"] == (6, 0.0)  # 1, 7, 9


def test_scratched_pick_is_refunded():
    rows, _ = t.score_cards([card()], [result(scratches="Horse A, Someone Else")])
    assert rows[0]["bets"]["picks", "Win"] == (0, 0.0)
    assert rows[0]["bets"]["picks", "Exacta box, top 3"] == (2, 99.5)


def test_uses_last_card_before_the_start_and_skips_late_ones():
    early, late = card("2026-12-31T01:00:00+00:00"), card("2026-12-31T05:00:00+00:00")
    rows, skipped = t.score_cards([early, card(), late], [result()])
    assert len(rows) == 1 and skipped["saved after the start"] == 1


def test_unusable_races_are_counted_not_hidden():
    _, skipped = t.score_cards([card(missing=["Horse Z"]), card(version="v2")], [result(payout=0)])
    assert skipped == {"app said PASS, field incomplete": 1, "result has no win or exacta payout": 1}
    assert t.score_cards([card()], [])[1] == {"no results entered yet": 1}


def test_start_times_roll_past_midnight():
    head = "Race Number  Wednesday, December 30, 2026\n {} ET\n"
    got = t.race_starts({1: head.format("11:30pm"), 2: head.format("12:05am"), 3: "no time here"})
    assert got == {1: "2026-12-31T04:30:00+00:00", 2: "2026-12-31T05:05:00+00:00"}


def test_results_pasted_in_two_goes_are_kept_together():
    race = lambda n: [{"race_number": n, "finishers": [{"number": "1", "win": 4.0}, {"number": "2"}]}]  # noqa: E731
    t.save_results("Gosford", "2026-12-30", race(1))
    t.save_results("Gosford", "2026-12-30", race(2))
    assert [r["race"] for r in t.load("results")[0]["races"]] == [1, 2]


def test_saving_uploads_and_hides_the_key_on_failure(monkeypatch):
    finished = {"meta": {"date": "2026-12-30", "track": "Gosford", "engine_version": "v"}, "races": []}
    sent = []
    monkeypatch.setattr(t, "_request", lambda path, token, method="GET", body=None: sent.append((method, path)))
    assert t.save_card(finished, repo="joe/record", token="secret")[0]
    assert sent[0][0] == "PUT" and sent[0][1].startswith("joe/record/contents/cards/2026-12-30_Gosford_")

    def refuse(*a, **k):
        raise OSError("secret")
    monkeypatch.setattr(t, "_request", refuse)
    ok, note = t.save_card(finished, repo="joe/record", token="secret")
    assert not ok and "secret" not in note
    assert not t.save_card(finished, temporary=True)[0]


def test_engine_version_ignores_page_changes(tmp_path):
    import handicapping_engine as e
    app = "x = 1\ndef analyze_card(ui):\n  return {}\n"
    (tmp_path / "handicapping_engine.py").write_text("pass")
    versions = []
    for src in (app.format(1), app.format(1).replace("x = 1", "x = 2"), app.format(2)):
        (tmp_path / "app2.py").write_text(src)
        versions.append(e.compute_engine_version(str(tmp_path)))
    assert versions[0] == versions[1] != versions[2]
