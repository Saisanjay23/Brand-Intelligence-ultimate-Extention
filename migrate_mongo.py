"""MongoDB Migration Tool: Local to Production.

Transfers all collections, documents, GridFS files/chunks (avatars, logos),
and indexes from a local MongoDB instance to a production MongoDB instance
(e.g., MongoDB Atlas, cloud VPS, or remote replica set).

Usage:
    # 1. Migrate all data from local to production:
    python migrate_mongo.py --target-uri "mongodb+srv://user:password@cluster.mongodb.net/?retryWrites=true&w=majority"

    # 2. Verify / compare counts without writing:
    python migrate_mongo.py --target-uri "mongodb+srv://user:password@cluster.mongodb.net" --verify-only

    # 3. Custom source/target DB names:
    python migrate_mongo.py --source-uri "mongodb://localhost:27017" --source-db brand_intelligence --target-uri "mongodb+srv://..." --target-db brand_intelligence
"""

from __future__ import annotations

import argparse
import sys
import time
from itertools import islice
from typing import Any

from bson.codec_options import DEFAULT_CODEC_OPTIONS
from pymongo import MongoClient
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import BulkWriteError, ConnectionFailure, PyMongoError, ServerSelectionTimeoutError


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Migrate Brand Intelligence MongoDB from local to production"
    )
    parser.add_argument(
        "--source-uri",
        default="mongodb://localhost:27017",
        help="Source MongoDB connection URI (default: mongodb://localhost:27017)",
    )
    parser.add_argument(
        "--source-db",
        default="brand_intelligence",
        help="Source database name (default: brand_intelligence)",
    )
    parser.add_argument(
        "--target-uri",
        required=True,
        help="Target (production) MongoDB URI (e.g., mongodb+srv://user:pass@cluster.mongodb.net)",
    )
    parser.add_argument(
        "--target-db",
        default="",
        help="Target database name (default: same as source-db)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=500,
        help="Batch size for copying documents (default: 500)",
    )
    parser.add_argument(
        "--drop-existing",
        action="store_true",
        help="Drop target collections if they already exist before copying",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Only compare document counts between source and target, do not write",
    )
    args = parser.parse_args()
    if not 1 <= args.batch_size <= sys.maxsize:
        parser.error("--batch-size must be a positive integer within the platform limit")
    return args


def get_client(uri: str, label: str) -> MongoClient:
    print(f"Connecting to {label} MongoDB...")
    try:
        c = MongoClient(uri, serverSelectionTimeoutMS=8000)
        c.admin.command("ping")
        print(f"  [OK] Connected to {label} successfully.")
        return c
    except (ConnectionFailure, ServerSelectionTimeoutError) as e:
        print(f"\n[ERROR] Failed to connect to {label} MongoDB:")
        print(f"  {type(e).__name__}: {e}")
        print("\nCommon fixes for Production MongoDB (e.g., MongoDB Atlas):")
        print("  1. Verify network access / IP allowlist (add your current public IP in Atlas).")
        print("  2. Check username and password (escape special characters like @, #, : with URL encoding).")
        print("  3. Ensure 'dnspython' is installed if using 'mongodb+srv://'.")
        sys.exit(1)


def _collections_to_drop(source: Database, target: Database, names: list[str]) -> set[str]:
    if source.name.casefold() != target.name.casefold():
        return set(names)

    # URIs can differ in hostname, credentials or replica-set member while
    # referring to exactly the same data. MongoDB's collection UUID survives
    # all of those differences. Compare all candidates before the first write.
    query = {"name": {"$in": names}}

    def metadata(database: Database):
        # URI options can otherwise decode UUIDs differently on each client.
        return database.with_options(codec_options=DEFAULT_CODEC_OPTIONS).list_collections(filter=query)

    source_ids = {c["name"]: c.get("info", {}).get("uuid") for c in metadata(source)}
    existing = set()
    for collection in metadata(target):
        name = collection["name"]
        target_id = collection.get("info", {}).get("uuid")
        if not target_id or not source_ids.get(name) or source_ids[name] == target_id:
            raise SystemExit(f"Refusing --drop-existing: cannot distinguish the target "
                             f"collection '{target.name}.{name}' from the source.")
        existing.add(name)
    return existing


def _copy_indexes(source: Collection, target: Collection) -> None:
    for name, spec in source.index_information().items():
        if name == "_id_":
            continue
        options = {k: spec[k] for k in ("unique", "partialFilterExpression", "expireAfterSeconds",
                                         "sparse", "collation", "hidden") if k in spec}
        try:
            target.create_index(spec["key"], name=name, **options)
        except PyMongoError as error:
            raise SystemExit(f"Could not create index '{name}' on {target.name}: "
                             f"{type(error).__name__}. Migration stopped.") from None


def _insert_batch(target: Collection, batch: list[dict[str, Any]]) -> int:
    try:
        result = target.insert_many(batch, ordered=False)
    except BulkWriteError as error:
        # Driver errors can contain the entire source document. Report codes
        # and counts, and never include the error object in the CLI output.
        details = error.details or {}
        errors = details.get("writeErrors", [])
        concerns = details.get("writeConcernErrors", [])
        inserted = details.get("nInserted", 0)
        if (concerns or not errors or any(e.get("code") != 11000 for e in errors)
                or inserted + len(errors) != len(batch)):
            codes = [e.get("code") for e in errors + concerns]
            raise SystemExit(f"Write failed for {target.name} (codes {codes}). Migration stopped.") from None
        # A different unique index can also report 11000. Skipping its error
        # would silently omit a new source document from the destination.
        existing_ids = [batch[e["index"]]["_id"] for e in errors]
        if target.count_documents({"_id": {"$in": existing_ids}}) != len(existing_ids):
            raise SystemExit(f"Conflicting unique key on {target.name}. Migration stopped.") from None
        return inserted
    except PyMongoError as error:
        raise SystemExit(f"Write failed for {target.name}: {type(error).__name__}. Migration stopped.") from None
    if not result.acknowledged:
        raise SystemExit(f"Unacknowledged write to {target.name}. Migration stopped.")
    return len(batch)


def main() -> None:
    args = parse_args()
    target_db_name = args.target_db if args.target_db else args.source_db

    print("=" * 65)
    print(" BRAND INTELLIGENCE - MONGODB MIGRATION TOOL")
    print("=" * 65)
    print(f"Source database: {args.source_db}")
    print(f"Target database: {target_db_name}")
    print("=" * 65)

    source_client = get_client(args.source_uri, "SOURCE (Local)")
    target_client = get_client(args.target_uri, "TARGET (Production)")

    s_db = source_client[args.source_db]
    t_db = target_client[target_db_name]

    source_collections = s_db.list_collection_names()
    # Filter out system collections
    collections_to_migrate = [c for c in source_collections if not c.startswith("system.")]

    if not collections_to_migrate:
        print(f"\n[WARNING] No collections found in source database '{args.source_db}'. Nothing to migrate.")
        return

    print(f"\nFound {len(collections_to_migrate)} collections in source:")
    for col_name in sorted(collections_to_migrate):
        cnt = s_db[col_name].count_documents({})
        print(f"  - {col_name:25} ({cnt:,} docs)")

    if args.verify_only:
        print("\n--- VERIFY ONLY MODE (no writes performed) ---")
        print(f"{'Collection':30} {'Source Count':15} {'Target Count':15} {'Status'}")
        print("-" * 70)
        for col_name in sorted(collections_to_migrate):
            s_cnt = s_db[col_name].count_documents({})
            t_cnt = t_db[col_name].count_documents({})
            status = "[MATCH]" if s_cnt == t_cnt else "[MISMATCH]"
            print(f"{col_name:30} {s_cnt:15,} {t_cnt:15,} {status}")
        return

    drop_names = _collections_to_drop(s_db, t_db, collections_to_migrate) if args.drop_existing else set()
    print("\nStarting migration...")
    start_total = time.time()
    total_docs_migrated = 0

    for col_name in collections_to_migrate:
        s_coll = s_db[col_name]
        t_coll = t_db[col_name]

        total_source_docs = s_coll.count_documents({})
        if col_name in drop_names:
            print(f"\nDropping target collection '{col_name}' as requested...")
            t_coll.drop()

        print(f"\nProcessing '{col_name}' ({total_source_docs:,} documents)...")
        if total_source_docs == 0 and not t_db.list_collection_names(filter={"name": col_name}):
            t_db.create_collection(col_name)
        _copy_indexes(s_coll, t_coll)
        cursor = s_coll.find({}, no_cursor_timeout=True)
        col_processed = 0
        col_inserted = 0
        try:
            docs = iter(cursor)
            while batch := list(islice(docs, args.batch_size)):
                col_inserted += _insert_batch(t_coll, batch)
                col_processed += len(batch)
                sys.stdout.write(f"\r  Processed {col_processed:,} / {total_source_docs:,} docs...")
                sys.stdout.flush()
        finally:
            cursor.close()
        print(f"\n  [OK] {col_inserted:,} inserted, {col_processed - col_inserted:,} already present.")
        total_docs_migrated += col_inserted

    elapsed = time.time() - start_total
    print("\n" + "=" * 65)
    print(f" MIGRATION COMPLETE in {elapsed:.1f}s — {total_docs_migrated:,} docs transferred")
    print("=" * 65)

    print("\nVerification Summary:")
    print(f"{'Collection':30} {'Source Count':15} {'Target Count':15} {'Status'}")
    print("-" * 70)
    for col_name in sorted(collections_to_migrate):
        s_cnt = s_db[col_name].count_documents({})
        t_cnt = t_db[col_name].count_documents({})
        status = "[MATCH]" if s_cnt == t_cnt else "[MISMATCH]"
        print(f"{col_name:30} {s_cnt:15,} {t_cnt:15,} {status}")

    print("\nNext Steps:")
    print("1. Update your .env (or server environment variables):")
    print("   Set MONGO_URI to the target connection string you supplied.")
    print(f"   MONGO_DB_NAME=\"{target_db_name}\"")
    print("2. Restart the backend service.")
    print("=" * 65)


if __name__ == "__main__":
    main()
