"""One client's stored configuration, and the two ways it can be written.

PURE LOGIC ONLY -- `_config_fields` is the shared normaliser behind both
`create` and `upsert` and touches no database, which is what lets it be
tested here (see this suite's own scope note).

THE DEFECTS THESE GUARD

  1. TWO CLIENTS BECOMING ONE. `create` and `upsert` are separate entry
     points -- one refuses an org id that is taken, the other edits what is
     already there. They must normalise a client's keywords IDENTICALLY, or
     a client created through one and edited through the other ends up with
     different structure for the same input.

  2. THE TWO KEYWORD LISTS MERGING. Individual names (people to protect)
     and domain/brand terms are different kinds of search term, curated
     separately and capped separately. Flattening them into one bag loses
     the distinction the Individual/Domain filter and the per-type scrape
     caps are both built on.
"""

from unittest.mock import AsyncMock

import pytest

from backend.database.repositories.client_repository import _config_fields


@pytest.mark.asyncio
async def test_quick_search_with_same_id_as_client_cannot_read_its_config(monkeypatch):
    from backend.database import storage_scope
    from backend.database.repositories import client_repository as clients, logo_repository as logos
    from backend.shared.errors import NotFoundError

    client_id = "quick-collision"
    collection = AsyncMock()
    collection.find_one.return_value = {"_id": client_id, "domain": "client.example"}
    monkeypatch.setattr(clients, "db", lambda: {"clients": collection})
    monkeypatch.setattr(logos, "db", lambda: pytest.fail("Quick search read client logos"))
    with storage_scope.use(storage_scope.QUICK):
        assert await clients.try_get(client_id) is None
        with pytest.raises(NotFoundError):
            await clients.get(client_id)
        assert await logos.list_for_keywords(client_id, ["brand"]) == []
    collection.find_one.assert_not_awaited()
    assert (await clients.get(client_id))["domain"] == "client.example"


def fields(**over):
    base = dict(
        name="Acme", domain="acme.com",
        name_keywords=None, domain_keywords=None,
        platform_limits_individual=None, platform_limits_domain=None,
        platform_tab_limits=None, cron=None, keyword_groups=None,
    )
    base.update(over)
    return _config_fields(**base)


def test_the_two_keyword_kinds_are_stored_separately():
    """Never one merged bag: an individual name must not turn up in the
    domain list, or it would be swept under the domain cap and filed as a
    brand term."""
    out = fields(name_keywords=["jane doe"], domain_keywords=["acme"])

    assert out["name_keywords"] == ["jane doe"]
    assert out["domain_keywords"] == ["acme"]
    assert "acme" not in out["name_keywords"]
    assert "jane doe" not in out["domain_keywords"]


def test_groups_win_over_the_flat_lists_when_both_are_sent():
    """`keyword_groups` is authoritative, so the flat lists are re-derived
    from it rather than trusted. A caller sending the two disagreeing
    cannot store them disagreeing."""
    out = fields(
        name_keywords=["stale"], domain_keywords=["stale-domain"],
        keyword_groups={
            "individual": [{"parent": "jane doe", "children": ["j. doe"]}],
            "domain": [{"parent": "acme", "children": []}],
        },
    )

    assert out["name_keywords"] == ["jane doe"]
    assert out["domain_keywords"] == ["acme"]
    assert "stale" not in out["name_keywords"]


def test_flat_lists_synthesise_groups_when_no_groups_are_sent():
    """A caller with no groups still gets a group per keyword -- one
    childless parent, which searches itself. Without this the keyword would
    be stored and never actually swept, since non-empty groups are treated
    as authoritative downstream."""
    out = fields(name_keywords=["jane doe"], domain_keywords=["acme"])

    assert out["keyword_groups"]["individual"] == [{"parent": "jane doe", "children": []}]
    assert out["keyword_groups"]["domain"] == [{"parent": "acme", "children": []}]


@pytest.mark.asyncio
async def test_edit_updates_existing_client_and_returns_stored_fields(monkeypatch):
    from pymongo import ReturnDocument

    from backend.api import clients

    collection = AsyncMock()
    stored = {"_id": "acme", "name": "New", "order": 8, "scheduler_platforms": ["youtube"]}
    collection.find_one_and_update.return_value = stored
    monkeypatch.setattr(clients.clients_db, "db", lambda: {"clients": collection})
    result = await clients.update_client(clients.ClientBody(name="New"), "acme")

    query, change = collection.find_one_and_update.await_args.args
    assert query == {"_id": "acme"}
    assert collection.find_one_and_update.await_args.kwargs["return_document"] == ReturnDocument.AFTER
    assert change["$set"] == fields(name="New", domain="")
    assert change["$unset"] == {"platform_limits": ""}
    assert result["name"] == "New" and result["order"] == 8
    assert result["scheduler_platforms"] == ["youtube"]


@pytest.mark.asyncio
async def test_edit_cannot_recreate_a_concurrently_deleted_client(monkeypatch):
    from backend.api import clients
    from backend.shared.errors import NotFoundError

    collection = AsyncMock()
    # A separate existence check would see the client, but it is gone by the write.
    collection.find_one.return_value = {"_id": "acme"}
    collection.find_one_and_update.return_value = None
    monkeypatch.setattr(clients.clients_db, "db", lambda: {"clients": collection})
    with pytest.raises(NotFoundError):
        await clients.update_client(clients.ClientBody(name="New"), "acme")
    assert not collection.find_one_and_update.await_args.kwargs.get("upsert", False)


def test_per_type_caps_stay_on_their_own_side():
    """An individual-keyword cap must not leak onto domain sweeps: they are
    tuned independently and mean different volumes of work."""
    out = fields(
        platform_limits_individual={"instagram": 5},
        platform_limits_domain={"instagram": 40},
    )

    assert out["platform_limits_individual"] == {"instagram": 5}
    assert out["platform_limits_domain"] == {"instagram": 40}


def test_absent_optional_config_becomes_empty_not_none():
    """Mongo stores what it is given; `None` for a cap map would read back
    as a missing map and defeat `_to_out`'s own defaults."""
    out = fields()

    assert out["platform_limits_individual"] == {}
    assert out["platform_limits_domain"] == {}
    assert out["platform_tab_limits"] == {}
    assert out["name_keywords"] == []
    assert out["domain_keywords"] == []


def test_scheduler_fields_defaults():
    from backend.database.repositories.client_repository import _to_out
    doc = {"_id": "test-org", "name": "Test Org"}
    client = _to_out(doc)
    assert client["scheduler_platforms"] == []
    assert client["scheduler_keyword_scope"] == ""
    assert client["scheduler_facebook_tabs"] == []
    assert client["scheduler_budget_minutes"] == 0

    # Non-empty values
    doc_configured = {
        "_id": "test-org",
        "name": "Test Org",
        "scheduler_platforms": ["facebook"],
        "scheduler_keyword_scope": "domain",
        "scheduler_facebook_tabs": ["pages", "groups"],
        "scheduler_budget_minutes": 25,
    }
    client_conf = _to_out(doc_configured)
    assert client_conf["scheduler_platforms"] == ["facebook"]
    assert client_conf["scheduler_keyword_scope"] == "domain"
    assert client_conf["scheduler_facebook_tabs"] == ["pages", "groups"]
    assert client_conf["scheduler_budget_minutes"] == 25

