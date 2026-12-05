"""One-off migration: a keyword in the USERNAME makes an existing profile High.

WHAT CHANGED. High Match (`name_exact_run`) used to look at the display name
only. An impersonator often keeps a harmless display name and puts the brand
in the handle -- "Abhay Kewlani" @GAUTAM_ADANI9 -- and every one of those sat
in Low. Discovery now checks the username too (shared/keywords.py::
best_match), with the keyword allowed anywhere in it: start, middle or end.

This applies the same rule to profiles saved before that change, so the
existing backlog gets the new grade without waiting for a re-scan.

WHICH KEYWORDS. The same set a live sweep grades against: every parent the
profile is filed under plus the children the client curated for it
(shared/keywords.py::match_terms_for), along with the profile's own stored
`match_term` and `matched_keywords`. A profile whose client no longer exists
still has those stored terms, so it is graded on them rather than skipped.

WHAT IT WRITES. Only `name_exact_run: True`, and `match_term` set to the
keyword the username contains, so the card's "graded against" chip names the
reason for the new grade. When several keywords match, the most specific
(most letters) wins -- the same tie-break best_match uses. `name_score` is
untouched: it is the display name's fuzzy Medium/Low band.

ONLY EVER RAISES. A profile already High is never touched, and nothing is
ever set back to False. Idempotent: re-running finds nothing left to do.

Usage:
    python -m backend.database.migrations.migrate_username_high_match --dry-run
    python -m backend.database.migrations.migrate_username_high_match
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter

from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import UpdateOne

from backend.config.settings import settings
from backend.shared import keywords as kw_groups
from backend.shared.text import contiguous_letters_match

BATCH = 500


def _client_terms(client_doc: dict) -> dict[str, tuple[str, ...]]:
    """parent (lowercased) -> every term a hit under it is graded against."""
    groups = kw_groups.groups_for_client(client_doc)
    out: dict[str, tuple[str, ...]] = {}
    for kw_type in kw_groups.KEYWORD_TYPES:
        for g in groups.get(kw_type, []):
            out[g["parent"].lower()] = kw_groups.match_terms_for(g["parent"], g["children"])
    return out


def username_match(doc: dict, client_terms: dict[str, tuple[str, ...]]) -> str:
    """The most specific keyword found inside this profile's username, or ""."""
    handle = str(doc.get("username") or "")
    if not handle:
        return ""
    terms: list[str] = []
    for parent in doc.get("keywords") or []:
        terms.extend(client_terms.get(str(parent).lower(), (parent,)))
    terms.append(doc.get("match_term") or "")
    terms.extend(doc.get("matched_keywords") or [])
    hits = [t for t in dict.fromkeys(str(t) for t in terms if t)
            if contiguous_letters_match(handle, t)]
    if not hits:
        return ""
    return max(hits, key=lambda t: sum(ch.isalnum() for ch in t))


async def migrate(dry_run: bool = False) -> None:
    client = AsyncIOMotorClient(settings.mongo_uri, serverSelectionTimeoutMS=5000)
    database = client[settings.mongo_db_name]
    coll = database["profiles"]

    terms_by_client = {
        str(c["_id"]): _client_terms(c) async for c in database["clients"].find({})
    }

    scanned = 0
    changes: list[tuple] = []
    per_platform: Counter = Counter()
    cursor = coll.find(
        {"name_exact_run": {"$ne": True}, "username": {"$nin": [None, ""]}},
        {"_id": 1, "client_id": 1, "platform": 1, "username": 1, "display_name": 1,
         "keywords": 1, "match_term": 1, "matched_keywords": 1},
    )
    async for doc in cursor:
        scanned += 1
        term = username_match(doc, terms_by_client.get(str(doc.get("client_id") or ""), {}))
        if term:
            changes.append((doc["_id"], term, doc))
            per_platform[str(doc.get("platform") or "?")] += 1

    print(f"checked {scanned} profile(s) not yet High; {len(changes)} have a keyword in the username")
    for platform, n in per_platform.most_common():
        print(f"  {platform:<10} {n}")
    if changes:
        print("\nsample:")
        for _id, term, doc in changes[:10]:
            print(f"  {doc.get('platform')}: {doc.get('display_name')!r} @{doc.get('username')}  -> High on {term!r}")

    if dry_run:
        print(f"\nDRY RUN -- nothing written. {len(changes)} profile(s) would become High.")
        client.close()
        return

    written = 0
    ops: list[UpdateOne] = []
    for _id, term, _doc in changes:
        ops.append(UpdateOne(
            {"_id": _id, "name_exact_run": {"$ne": True}},
            {"$set": {"name_exact_run": True, "match_term": term}},
        ))
        if len(ops) >= BATCH:
            written += (await coll.bulk_write(ops, ordered=False)).modified_count
            ops = []
    if ops:
        written += (await coll.bulk_write(ops, ordered=False)).modified_count

    print(f"\nupdated {written} profile(s) to High.")
    client.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    args = ap.parse_args()
    asyncio.run(migrate(args.dry_run))


if __name__ == "__main__":
    main()
