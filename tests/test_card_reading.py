"""Checks that every runner on a race card reaches the handicapping model."""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import handicapping_engine as e  # noqa: E402

RUNNER = "  {name} (126)  9 To 2  Sire: Farnan  LIFE  9\n  Owner: A Person  Dam: Mare\n  {num}.  Red Cap  Dam Sire: Old Horse\n"


def au_page(race, first, names, start=True):
    head = f"  Race Number     Wednesday\n   9:45pm ET\n   {race}\n" if start else f"  Race {race} continued\n"
    return head + "".join(RUNNER.format(name=n, num=i) for i, n in enumerate(names, first))


def test_first_page_of_each_race_stays_with_its_race():
    pages = [
        au_page(1, 1, ["Alpha One"]), au_page(1, 2, ["Bravo Two"], start=False),
        au_page(2, 1, ["Carol Three"]),
        au_page(3, 1, ["Delta Four"]), au_page(3, 2, ["Echo Five"], start=False),
    ]
    got = {r: v["pages"] for r, v in e.map_race_text(pages, 3).items()}
    assert got == {1: [0, 1], 2: [2], 3: [3, 4]}


def test_long_races_are_not_cut():
    names = [f"Horse {chr(65 + i)}x" for i in range(20)]
    page = au_page(1, 1, names).replace("Owner:", " " * 4000 + "Owner:")
    text = e.map_race_text([page, au_page(1, 21, ["Last Horse"], start=False)], 1)[1]["text"]
    assert [r["name"] for r in e.list_card_runners(text)] == names + ["Last Horse"]


def test_race_too_long_to_send_whole_falls_back_to_the_pdf():
    pages = [au_page(1, 1, ["Alpha One"]), au_page(1, 2, ["B"], start=False) + "word " * 40000, au_page(2, 1, ["C D"])]
    assert list(e.map_race_text(pages, 2)) == [2]


def test_heading_partway_down_a_page_keeps_the_previous_race_whole():
    pages = ["Race 1\n" + "x" * 900, "y" * 600 + "\nRace 2\n" + "z" * 900]
    got = {r: v["pages"] for r, v in e.map_race_text(pages, 2).items()}
    assert got == {1: [0, 1], 2: [1]}


def test_missing_runners_respect_scratches_by_number_name_and_emergency():
    runners = [{"number": n, "name": m} for n, m in
               [("1", "Alpha One (NZ)"), ("2", "Bravo Two"), ("3", "Carol Three"), ("4", "Delta Four"), ("17e", "Echo Five")]]
    scr = e.parse_scratches_text("R4: 2, 4")
    rated = [{"horse_name": "ALPHA ONE"}]
    assert e.find_missing_runners(runners, rated, 4, scr) == ["Carol Three"]
    assert e.find_missing_runners(runners, rated, 4, e.parse_scratches_text("Scratch: Carol Three")) == ["Bravo Two", "Delta Four"]


def test_scratched_emergency_is_removed_even_without_the_e():
    kept, _ = e.filter_scratched_contenders([{"program_number": "17e", "horse_name": "Echo Five"}], 4, e.parse_scratches_text("R4: 17"))
    assert kept == []


def test_runner_list_falls_back_to_the_parser_line():
    sheet = "**RUNNERS:** 1|Alpha One; 2|Bravo Two (IRE); 1A|Carol Three\nDistance: 1200m"
    assert [r["number"] for r in e.list_card_runners("unknown layout", sheet)] == ["1", "2", "1A"]


def test_merge_adds_only_new_runners():
    out = e.merge_contenders([{"horse_name": "Alpha One"}], [{"horse_name": "Alpha One (NZ)"}, {"horse_name": "Bravo Two"}])
    assert [h["horse_name"] for h in out] == ["Alpha One", "Bravo Two"]


@pytest.mark.parametrize("pdf,total,counts", [
    ("temp_race_card.pdf", 13, [11, 8, 7, 9, 7, 7, 9, 9, 12, 10, 10, 11, 13]),
])
def test_real_us_card(pdf, total, counts):
    pytest.importorskip("fitz")
    path = os.path.join(ROOT, pdf)
    if not os.path.exists(path):
        pytest.skip("card not in this checkout")
    slices = e.slice_pdf_pages_by_race(path, total)
    assert [len(e.list_card_runners(slices[r]["text"])) for r in range(1, total + 1)] == counts


def test_cover_pages_do_not_hide_the_first_races():
    start = "6 Furlongs   TEST PARK - Thursday, December 31, 2026  \n" + "runner " * 50
    more = "Continued from previous page - TEST PARK - Thursday, December 31, 2026, Race: 3\n" + "runner " * 50
    pages = ["TEST PARK, Thursday, 12/31/26 Horses In Today", "Profile Sheet", start, start, start, more]
    assert {r: v["pages"] for r, v in e.map_race_text(pages, 3).items()} == {1: [2], 2: [3], 3: [4, 5]}
