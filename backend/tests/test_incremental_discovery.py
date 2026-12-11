"""No-miss incremental discovery: the cap counts only results the client does
not have yet, known profiles need no name-recovering visit, and a renamed
account goes back to the New tab.

The rule that matters most is checked first: a sweep NEVER reads less than
it used to. People search is sorted by relevance, new impersonators rank low,
so stopping at known results would hide them on every run.
"""

from __future__ import annotations

import pytest

from backend.database.repositories import profile_repository as PR
from backend.discovery import runner as R
from backend.platforms.facebook.discovery_engine import _worth_visiting, capped_hits
from backend.platforms.scan_options import (DiscoveryOptions, cap_prefix, cap_reached, idents,
                                            is_known, is_known_named, new_count, normalize_url)
from backend.shared.models.hit import Hit
from backend.shared.models.row import Row
from backend.tests.test_discovery_sequential_and_caps import FakeSweep, _job, _session, _sweep, _wire


def _u(name: str) -> dict:
    return {"username": name, "url": f"https://x.com/{name}"}


def _opts(cap: int, known=(), total: int = 0, counting: bool = True) -> DiscoveryOptions:
    return DiscoveryOptions(max_results=cap, known=frozenset(known),
                            cap_counts_new=counting, max_total=total)


class TestOffIsExactlyTheOldRule:
    """With counting off, or nothing known, every helper answers what the
    old `len(x) >= cap` / `x[:cap]` did."""

    @pytest.mark.parametrize("counting,known", [(False, {"a", "b"}), (True, ())])
    def test_same_as_before(self, counting, known):
        items = [_u(n) for n in "abcdef"]
        o = _opts(3, known, counting=counting)
        assert cap_prefix(o, items) == items[:3]
        assert cap_reached(o, items[:3]) and not cap_reached(o, items[:2])
        assert new_count(o, items) == 6

    def test_uncapped_never_reached_never_trimmed(self):
        o = _opts(0, {"a"})
        items = [_u(n) for n in "abc"]
        assert not cap_reached(o, items) and cap_prefix(o, items) == items


class TestTheCapCountsOnlyNew:
    def test_known_results_do_not_use_the_cap(self):
        # 3 known accounts on top, the new impersonator below them
        items = [_u(n) for n in ["k1", "k2", "k3", "fake1", "fake2"]]
        o = _opts(2, {"k1", "k2", "k3"})
        assert not cap_reached(o, items[:4]), "known accounts used up the cap"
        assert cap_reached(o, items)
        assert cap_prefix(o, items) == items, "the new ones below known ones are kept"

    def test_never_less_than_the_old_rule(self):
        items = [_u(f"p{i}") for i in range(30)]
        for known in ({"p0", "p5"}, {f"p{i}" for i in range(0, 30, 2)}, set()):
            o = _opts(7, known, total=28)
            assert len(cap_prefix(o, items)) >= len(items[:7])

    def test_the_cut_is_right_after_the_cap_th_new_one(self):
        items = [_u(n) for n in ["n1", "k1", "n2", "k2", "n3", "k3"]]
        assert [i["username"] for i in cap_prefix(_opts(2, {"k1", "k2", "k3"}), items)] == \
            ["n1", "k1", "n2"]

    def test_the_ceiling_bounds_a_sea_of_known_results(self):
        items = [_u(f"k{i}") for i in range(100)] + [_u("fake")]
        o = _opts(5, {f"k{i}" for i in range(100)}, total=20)
        assert cap_reached(o, items[:20])
        assert len(cap_prefix(o, items)) == 20

    def test_a_prefix_so_streamed_rows_are_never_disowned(self):
        items = [_u(n) for n in ["k1", "n1", "k2", "n2", "n3", "n4"]]
        o = _opts(3, {"k1", "k2"}, total=50)
        full = cap_prefix(o, items)
        for upto in range(len(items) + 1):
            part = cap_prefix(o, items[:upto])
            assert full[: len(part)] == part


class TestMatching:
    def test_url_forms_are_one_url(self):
        a = normalize_url("http://www.Facebook.com/Acme.Support/?ref=br_rs#x")
        assert a == normalize_url("https://facebook.com/acme.support") == "https://facebook.com/acme.support"
        assert normalize_url("https://m.facebook.com/acme") == "https://facebook.com/acme"

    def test_a_row_a_dict_an_object_and_a_bare_id(self):
        row = Row(url="https://x.com/Acme", target="acme", original_feed="", status="OK",
                  profile_id="123", username="@Acme")
        assert {"123", "acme", "https://x.com/acme"} <= idents(row)
        assert idents("987") == {"987"}

        class U:
            entity_id, handle, url = "55", "Brand", "https://x.com/brand"
        assert {"55", "brand"} <= idents(U())

    def test_known_by_any_one_identifier(self):
        o = _opts(5, {"123"})
        assert is_known(o, {"entity_id": "123", "username": "renamed_now"})
        assert not is_known(o, {"entity_id": "999", "username": "acme"})


class TestFacebook:
    def _hit(self, eid: str, source: str = "graphql") -> Hit:
        return Hit(entity_id=eid, name=f"n{eid}", url=f"https://facebook.com/{eid}",
                   source=source, keyword="acme")

    def test_final_trim_counts_only_new(self):
        hits = [self._hit(e) for e in ["k1", "k2", "n1", "n2", "n3"]]
        o = _opts(2, {"k1", "k2"}, total=40)
        assert [h.entity_id for h in capped_hits(hits, 2, o)] == ["k1", "k2", "n1", "n2"]
        assert [h.entity_id for h in capped_hits(hits, 2)] == ["k1", "k2"], "old call unchanged"

    def test_room_for_backfills_counts_only_new(self):
        # 3 parsed, 2 of them known: with a cap of 3 there is room for 2 more
        o = _opts(3, {"k1", "k2"})
        parsed = [self._hit(e) for e in ["k1", "k2", "n1"]]
        room = _worth_visiting({"m1", "m2", "m3"}, cap=3, parsed=new_count(o, parsed),
                               order=["m1", "m2", "m3"])
        assert room == {"m1", "m2"}

    def test_a_profile_stored_with_a_name_is_not_visited(self):
        o = DiscoveryOptions(known_named=frozenset({"111"}))
        assert is_known_named(o, "111")
        assert not is_known_named(o, "222")


class TestRenames:
    def test_a_new_handle_is_a_rename(self):
        assert PR._renamed({"display_name": "Acme", "username": "acme"},
                           {"display_name": "Acme", "username": "acme_support"}) == \
            {"previous_username": "acme"}

    def test_a_new_name_is_a_rename(self):
        assert PR._renamed({"display_name": "Jane's Bakery", "username": "jb"},
                           {"display_name": "Acme Support", "username": "jb"}) == \
            {"previous_display_name": "Jane's Bakery"}

    @pytest.mark.parametrize("old,new", [
        ("Acme Corp", "ACME  corp"),            # case, spacing
        ("Acme Corp", "Acme Corp ✨"),          # an emoji
        ("Acme Corporation", "Acme Corpor…"),   # cut short on one page
        ("Acme", ""),                           # this sweep did not read it
    ])
    def test_cosmetic_changes_are_not_renames(self, old, new):
        assert PR._renamed({"display_name": old}, {"display_name": new}) == {}

    def test_a_handle_learnt_from_an_id_is_not_a_rename(self):
        assert PR._renamed({"username": "100082345"}, {"username": "acme.page"}) == {}

    def test_a_rename_puts_it_back_in_the_new_tab(self):
        clause = PR._age_clause("new")
        assert any("name_changed_at" in leg for leg in clause["$or"])
        old = PR._age_clause("old")
        assert any("name_changed_at" in str(leg) for leg in old["$and"])


# ---------------------------------------------------------------- the runner

class TestTheRunnerHandsTheEngineWhatItKnows:
    @pytest.mark.asyncio
    async def test_known_profiles_ceiling_and_learning(self, monkeypatch):
        pool, _ = _wire(monkeypatch, [_session("s1")])
        seen: list[tuple] = []

        class Disc:
            def __init__(self, options, ctx, anonymous=False):
                self.o = options

            async def sweep(self, keyword, tab):
                seen.append((keyword, tab, self.o.cap_counts_new, set(self.o.known),
                             self.o.max_results, self.o.max_total))
                row = Row(url=f"https://facebook.com/{keyword}-{tab}", target=keyword,
                          original_feed="", status="OK", profile_name=keyword)
                return FakeSweep(hits=[row])

        pool.plat.discoverer = lambda: Disc

        async def _known(client_id, platform):
            assert (client_id, platform) == ("client1", "facebook")
            return frozenset({"stored1"}), frozenset({"stored1"})

        monkeypatch.setattr(R.profiles_db, "known_identifiers", _known)
        monkeypatch.setattr(R.settings, "discovery_cap_depth_multiplier", 4.0)
        await _sweep(_job(["alpha"]), max_results=10)

        assert seen, "no sweep ran"
        first = seen[0]
        assert first[2] is True and "stored1" in first[3]
        assert first[4] == 10 and first[5] == 40, "ceiling = cap x multiplier"
        # what the first tab found is known to the next one
        assert f"https://facebook.com/alpha-{seen[0][1]}" in seen[1][3]

    @pytest.mark.asyncio
    async def test_switched_off_the_sweep_is_as_before(self, monkeypatch):
        pool, trace = _wire(monkeypatch, [_session("s1")])
        monkeypatch.setattr(R.settings, "discovery_cap_counts_new_only", False)
        monkeypatch.setattr(R.settings, "discovery_skip_known_profile_visits", False)
        called = []

        async def _known(*a):
            called.append(a)
            return frozenset({"x"}), frozenset()

        monkeypatch.setattr(R.profiles_db, "known_identifiers", _known)
        await _sweep(_job(["alpha"]), max_results=10)
        assert called == [] and trace.sweeps

    @pytest.mark.asyncio
    async def test_an_unreadable_store_never_stops_the_sweep(self, monkeypatch):
        _, trace = _wire(monkeypatch, [_session("s1")])

        async def _broken(*a):
            raise RuntimeError("mongo down")

        monkeypatch.setattr(R.profiles_db, "known_identifiers", _broken)
        await _sweep(_job(["alpha"]), max_results=10)
        assert len(trace.sweeps) == 3
