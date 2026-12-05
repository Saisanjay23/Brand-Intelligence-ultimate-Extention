"""A keyword in the USERNAME makes a profile a High match, on every platform.

THE COMPLAINT. High Match looked at the display name only. Impersonators
often keep a harmless display name and put the brand in the handle --
"Abhay Kewlani" @GAUTAM_ADANI9 -- and every one of those sat in Low. On live
data that was 838 saved profiles across X, Instagram, Facebook, Telegram,
Threads and YouTube.

WHAT IS PINNED HERE
  the username counts          keyword at the start, middle or end of it
  the display name still counts nothing that was High stops being High
  the score is unchanged       name_score stays the display name's band
  a numeric id is no handle    a platform's fallback id can't make High
  analysis agrees              Row.name_exact_run reads the username too
  old rows catch up            the migration grades saved profiles the same way
"""

from __future__ import annotations

import pytest

from backend.database.migrations.migrate_username_high_match import username_match
from backend.discovery.runner import row_to_fields
from backend.shared import keywords as K
from backend.shared.models.row import Row
from backend.shared.text import contiguous_letters_match, name_score


def _fields(name: str, username: str, keyword: str = "Gautam Adani", children=()):
    plans = K.build_plans({"keyword_groups": {"individual": [
        {"parent": keyword, "children": list(children)}]}})
    row = Row(url=f"https://example.com/{username or 'x'}", target=keyword,
              profile_name=name, username=username)
    return row_to_fields(row, plans[0].parent, "", targets=plans[0].targets)


class TestTheUsernameCounts:

    @pytest.mark.parametrize("handle", [
        "gautam_adani18",            # start
        "the.gautamadani.official",  # middle
        "AGENT_GAUTAM_ADANI",        # end
        "GAUTAM_ADANI9",             # the live case
    ])
    def test_keyword_anywhere_in_the_username_is_high(self, handle):
        got = _fields("Abhay Kewlani", handle)
        assert got["name_exact_run"] is True
        assert got["match_term"] == "Gautam Adani"

    def test_a_curated_child_in_the_username_is_high_and_named(self):
        got = _fields("Random Person", "real_adanigroup_support",
                      keyword="Gautam Adani", children=["adani group"])
        assert got["name_exact_run"] is True
        assert got["match_term"] == "adani group"

    def test_username_without_the_keyword_is_not_high(self):
        assert _fields("Abhay Kewlani", "abhay.k")["name_exact_run"] is False

    def test_a_numeric_platform_id_never_makes_high(self):
        assert _fields("Abhay Kewlani", "61593498779046")["name_exact_run"] is False


class TestNothingElseMoves:

    def test_display_name_match_is_still_high(self):
        assert _fields("Gautam Adani Official", "61593498779046")["name_exact_run"] is True

    def test_name_score_is_still_the_display_names(self):
        got = _fields("Abhay Kewlani", "GAUTAM_ADANI9")
        assert got["name_score"] == name_score("Abhay Kewlani", "Gautam Adani")

    def test_best_match_without_a_handle_is_unchanged(self):
        plan = K.build_plans({"name_keywords": ["Gautam Adani"]})[0]
        m = K.best_match(plan, "Abhay Kewlani", name_score, contiguous_letters_match)
        assert m.exact_run is False


class TestAnalysisAgrees:

    def test_row_property_reads_the_username(self):
        row = Row(url="u", target="Gautam Adani", profile_name="Abhay Kewlani",
                  username="GAUTAM_ADANI9")
        assert row.name_exact_run is True

    def test_row_property_without_username_is_unchanged(self):
        row = Row(url="u", target="Gautam Adani", profile_name="Abhay Kewlani")
        assert row.name_exact_run is False


class TestSavedProfilesCatchUp:

    def test_migration_finds_the_keyword_in_the_username(self):
        doc = {"username": "GAUTAM_ADANI9", "keywords": ["Gautam Adani"]}
        assert username_match(doc, {}) == "Gautam Adani"

    def test_migration_uses_the_clients_children_and_prefers_the_most_specific(self):
        doc = {"username": "jeet_adani_official", "keywords": ["Jeet Adani"]}
        terms = {"jeet adani": ("Jeet Adani", "adani")}
        assert username_match(doc, terms) == "Jeet Adani"

    def test_migration_leaves_a_non_matching_username_alone(self):
        doc = {"username": "abhay.k", "keywords": ["Gautam Adani"], "match_term": "Gautam Adani"}
        assert username_match(doc, {}) == ""

    def test_migration_ignores_a_profile_with_no_username(self):
        assert username_match({"username": "", "keywords": ["Gautam Adani"]}, {}) == ""
