"""Checks what the scratches box understands."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import handicapping_engine as e  # noqa: E402

EQUIBASE = """Last Updated: July 14, 1:30 PM ET
Current Track Conditions:
Dirt: Fast
Scheduled First Post: 12:55 PM ET
Race: 2\tChanges\tTime Posted
#2   \tRollofthesoul \tScratched - Veterinarian\t1:30 PM ET
#6   \tThe Brown Egg \tWeight Carried - 120 lbs changed to 121 lbs\t12:29 PM ET
Race: 5\tChanges\tTime Posted
#1   \tRoyal Suspect \tOverweight - 1 lbs\t12:29 PM ET
 \tWeight Carried - 120 lbs changed to 121 lbs\t12:29 PM ET
#9   \tTwo Thirty A. M. \tScratched - Reason Unavailable\t11:02 AM ET
 \tScratch Reason - Reason Unavailable changed to Stewards\t12:30 PM ET
"""


def test_pasted_equibase_page_scratches_only_scratched_horses():
    parsed = e.parse_scratches_text(EQUIBASE)
    assert parsed["by_race_nums"] == {2: {"2"}, 5: {"9"}}
    assert parsed["by_race_names"] == {2: {"rollofthesoul"}, 5: {"two thirty a. m."}}
    assert not parsed["global_names"]


@pytest.mark.parametrize("text,nums", [
    ("R1: 2, 5", {1: {"2", "5"}}),
    ("R1: 2, 5 | R3: #4 Horse Name", {1: {"2", "5"}, 3: {"4"}}),
    ("Race 3 - #4, #7\nR4 #6 Credit Risk", {3: {"4", "7"}, 4: {"6"}}),
    ("R4: 3 scratched 7:30 AM", {4: {"3"}}),
    ("R4: #3 rider J Smith\nR5: 1A, 17e", {5: {"1A", "17E"}}),
    ("Rail out 6m\nHeavy 8", {}),
])
def test_typed_scratches(text, nums):
    assert e.parse_scratches_text(text)["by_race_nums"] == nums


def test_description_lists_what_was_read_or_nothing():
    assert e.describe_scratches(e.parse_scratches_text("R10: 3\nR2: 12, 4")) == "R2: #4, #12 · R10: #3"
    assert e.describe_scratches(e.parse_scratches_text("Weather fine")) == ""
