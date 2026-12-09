"""The destructive migration path must establish a distinct destination before writing."""

import sys
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from pymongo.errors import BulkWriteError, OperationFailure

import migrate_mongo


def _database(name, ids):
    db = MagicMock()
    db.name = name
    db.with_options.return_value = db
    db.list_collection_names.return_value = list(ids)
    db.list_collections.return_value = [
        {"name": key, "info": {"uuid": value} if value else {}} for key, value in ids.items()
    ]
    collections = {}
    for key in ids:
        collection = MagicMock()
        collection.count_documents.return_value = 1
        cursor = collection.find.return_value
        cursor.__iter__.return_value = [{"_id": key}]
        collection.index_information.return_value = {}
        collections[key] = collection
    db.__getitem__.side_effect = collections.__getitem__
    return db


def _invoke(monkeypatch, source, target, *extra, drop=True):
    clients = []
    for db in (source, target):
        client = MagicMock()
        client.__getitem__.return_value = db
        clients.append(client)
    monkeypatch.setattr(migrate_mongo, "MongoClient", MagicMock(side_effect=clients))
    monkeypatch.setattr(sys, "argv", [
        "migrate_mongo.py", "--source-uri", "mongodb://source:source-secret@localhost",
        "--target-uri", "mongodb://target:target-secret@127.0.0.1",
        "--source-db", source.name, "--target-db", target.name, *(["--drop-existing"] if drop else []), *extra,
    ])
    migrate_mongo.main()


@pytest.mark.parametrize("missing_id", [False, True])
def test_uncertain_or_shared_collection_identity_aborts_before_any_drop(monkeypatch, missing_id):
    shared = uuid4()
    source = _database("brands", {"earlier": uuid4(), "profiles": shared})
    target = _database("brands", {"earlier": uuid4(), "profiles": None if missing_id else shared})
    with pytest.raises(SystemExit, match="profiles"):
        _invoke(monkeypatch, source, target)
    for name in ("earlier", "profiles"):
        target[name].drop.assert_not_called()
        target[name].insert_many.assert_not_called()


@pytest.mark.parametrize("target_name", ["brands", "brands_copy"])
def test_distinct_destination_copies_records_without_printing_credentials(monkeypatch, capsys, target_name):
    source = _database("brands", {"profiles": uuid4()})
    target = _database(target_name, {"profiles": uuid4()})
    _invoke(monkeypatch, source, target)
    target["profiles"].drop.assert_called_once()
    target["profiles"].insert_many.assert_called_once_with([{"_id": "profiles"}], ordered=False)
    output = capsys.readouterr().out
    assert "source-secret" not in output and "target-secret" not in output


def test_verify_only_can_compare_the_same_database(monkeypatch):
    db = _database("brands", {"profiles": uuid4()})
    _invoke(monkeypatch, db, db, "--verify-only")
    db["profiles"].drop.assert_not_called()
    db["profiles"].insert_many.assert_not_called()


@pytest.mark.parametrize("source_count,ttl", [(0, 0), (1, 86400)])
def test_ttl_indexes_survive_migration_even_on_empty_collections(monkeypatch, source_count, ttl):
    source = _database("brands", {"evidence": uuid4()})
    target = _database("copy", {"evidence": uuid4()})
    source["evidence"].count_documents.return_value = source_count
    source["evidence"].find.return_value.__iter__.return_value = [{"_id": 1}] if source_count else []
    source["evidence"].index_information.return_value = {
        "retain": {"v": 2, "key": [("expires_at", 1)], "expireAfterSeconds": ttl},
    }
    _invoke(monkeypatch, source, target)
    target["evidence"].create_index.assert_called_once_with(
        [("expires_at", 1)], name="retain", expireAfterSeconds=ttl)


def test_index_failure_stops_migration_without_printing_records(monkeypatch, capsys):
    source = _database("brands", {"evidence": uuid4()})
    target = _database("copy", {"evidence": uuid4()})
    source["evidence"].index_information.return_value = {
        "retain": {"key": [("expires_at", 1)], "expireAfterSeconds": 0},
    }
    target["evidence"].create_index.side_effect = OperationFailure("private-record")
    with pytest.raises(SystemExit, match="retain") as err:
        _invoke(monkeypatch, source, target)
    assert "private-record" not in str(err.value) + capsys.readouterr().out


@pytest.mark.parametrize("batch_size", ["1", "500"])
@pytest.mark.parametrize("write_code,concerns", [(121, []), (11000, [{"code": 64}])])
def test_partial_write_never_reports_success_or_discloses_the_operation(
    monkeypatch, capsys, batch_size, write_code, concerns,
):
    source = _database("brands", {"evidence": uuid4()})
    target = _database("copy", {"evidence": uuid4()})
    target["evidence"].insert_many.side_effect = BulkWriteError({
        "nInserted": 0, "writeConcernErrors": concerns, "writeErrors": [
            {"code": write_code, "index": 0, "op": {"secret": "private-record"}},
        ],
    })
    with pytest.raises(SystemExit) as err:
        _invoke(monkeypatch, source, target, "--batch-size", batch_size)
    output = capsys.readouterr().out + str(err.value)
    assert "private-record" not in output and "MIGRATION COMPLETE" not in output


@pytest.mark.parametrize("id_exists", [True, False])
def test_duplicate_key_is_resumable_only_for_a_document_already_present(monkeypatch, capsys, id_exists):
    source = _database("brands", {"evidence": uuid4()})
    target = _database("copy", {"evidence": uuid4()})
    target["evidence"].insert_many.side_effect = BulkWriteError({
        "nInserted": 0, "writeErrors": [{"code": 11000, "index": 0}], "writeConcernErrors": [],
    })
    target["evidence"].count_documents.side_effect = lambda query: int(id_exists)
    if id_exists:
        _invoke(monkeypatch, source, target, drop=False)
        assert "0 docs transferred" in capsys.readouterr().out
    else:
        with pytest.raises(SystemExit):
            _invoke(monkeypatch, source, target, drop=False)
    target["evidence"].count_documents.assert_any_call({"_id": {"$in": ["evidence"]}})
