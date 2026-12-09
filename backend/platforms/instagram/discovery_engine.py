"""Instagram discovery engine: search, crawling, pagination, and profile
extraction, keywords in, candidate accounts out.

Also owns the browser session (login/checkpoint detection) and the payload
parsing (InstagramUser + friends): both are produced here first and re-used
by analysis_engine.py, which imports them rather than redefining them, so
there is exactly one definition of each across the two files.

Strategy: directly hit the Instagram Mobile API via Playwright's API context
using a spoofed Android User-Agent. This bypasses the web UI and returns a
robust JSON payload with up to 100+ users per request, with pagination to
fetch all available profiles for the keyword while respecting rate limits.
"""

from __future__ import annotations

import asyncio
import functools
import itertools
import json
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterator, Optional
from urllib.parse import quote

from backend.platforms.scan_options import cancelled
from backend.shared import diagnostics
from backend.shared.avatars import extract_instagram_hd_avatar, looks_like_placeholder
from backend.shared.extraction import run_strategies
from backend.shared.pushback import (
    CHALLENGED, STOP_CODE, THROTTLED, UNKNOWN, Signal, governor_for, note_response,
)
from backend.shared.resilience import classify_failure
from backend.shared.schema_probe import SchemaProbe, probe_or_null
from backend.shared.models.row import Row
from backend.shared.text import iter_dicts
from backend.stealth import levels as stealth_levels
from backend.stealth.browser import Session

# Session / login state

ME = "https://www.instagram.com/accounts/edit/"

RE_LOGIN = re.compile(
    # The first three are the classic logged-out pages. The rest are the
    # modern "saved login" wall, which is what a dead session actually gets
    # served now, it never says "log in" anywhere, which is precisely how
    # it slipped past this check. Belt and braces alongside expect_path in
    # check_session; neither is trusted alone.
    r"(Log in to Instagram|Sign up to see|Log In\b.*Sign Up|"
    r"Phone number, username, or email|"
    r"Use another profile|Create new account|"
    r"See everyday moments from your close friends)",
    re.I,
)
RE_CHECKPOINT = re.compile(
    r"(challenge_required|Suspicious Login|"
    r"We Detected An Unusual Login|confirm it.s you|"
    r"Help Us Confirm|"
    # "We suspect automated behavior on your account" -- the warning that
    # comes before a restriction. The account needs a person to open it and
    # dismiss the warning; every automated visit after it raises the risk.
    r"suspect\w*\s+automated|automated\s+behaviou?r)",
    re.I,
)
RE_GONE = re.compile(
    r"(Sorry, this page isn.t available|" r"user not found|page not found|"
    # Instagram's current wording (seen 2026-11-18 on a missing handle):
    # "Profile isn't available / The link may be broken, or the profile may
    # have been removed." Without it a removed profile read as PARTIAL
    # "profile payload not seen", which also counts towards the soft-block
    # streak -- a deleted account could make the tool think it was blocked.
    r"Profile isn.t available|the profile may have been removed)", re.I
)


class InstagramSession(Session):
    """The Instagram-specific half of `Session` (backend/stealth/browser.py):
    owns nothing but whether a cookie set is still logged in. Loaded
    dynamically by backend/platforms/registry.py's `session_path` entry
    for "instagram", constructed by session_for_job()
    (backend/sessions/manager.py) whenever a job needs a live Instagram
    browser context."""

    # Same reasoning as FacebookSession -- same company, same CDN, same
    # server-side signal. Measured: an Instagram profile visit requests 33
    # images from instagram.*.fna.fbcdn.net, 23% of its traffic, none of
    # which reached Meta while they were being stubbed. See
    # Session.ALWAYS_LOAD_IMAGES.
    ALWAYS_LOAD_IMAGES = True

    # Discovery opens instagram.com itself, on the tab it searches from, and
    # does its own dwell there (Discovery._search_tab), so the generic
    # warm-up would be a second home-feed load seconds before it. Analysis
    # goes straight to profiles and keeps the generic warm-up. Read by
    # Session._warmup.
    WARMUP_BY_ENGINE = True

    async def check_session(self) -> bool:  # type: ignore[override]
        """WHAT: are these cookies still logged in? HOW: visits the
        authenticated-only /accounts/edit/ page and asks
        Session.check_session() to confirm the browser actually landed
        there rather than on a login/checkpoint wall.

        expect_path is what actually catches a dead Instagram session: the
        logged-out redirect lands on `instagram.com/#`, which trips none
        of the negative patterns. LINKED TO: stealth/browser.py::
        Session.check_session; sessions/manager.py consumes the verdict."""
        return await super().check_session(
            ME, RE_LOGIN, RE_CHECKPOINT, expect_path="/accounts/edit",
        )


# Payload parsing (profile extraction)
# Reading Instagram's own API payloads.
#
# Instagram serves the web client from a private JSON API rather than a
# GraphQL document, so interception targets those endpoints directly:
#
#     /api/v1/users/web_profile_info/    the profile: counts, bio, newest posts
#     /api/v1/fbsearch/topsearch/        search results: users[].user
#     /graphql/query                     newer builds move profile data here
#
# The profile payload is unusually complete, it carries the newest twelve
# posts with unix timestamps, so the last-post date needs no extra request.
#
# NOT AVAILABLE: account creation date. Instagram exposes it only inside
# "About this account", which is an authenticated interactive panel, so that
# column stays blank rather than guessed, the same call made for Facebook.

# Every response worth reading a profile out of. Substring-matched against
# the response URL, so each entry must be a fragment that really appears.
#
# `api/graphql` was the missing one, and its absence was the single largest
# source of data loss in this engine. Confirmed live (2026-08-22, a real
# logged-in profile visit): the modern web client answers a profile
# navigation with `https://www.instagram.com/api/graphql`, whose
# `data.user` object carries the whole record as TYPED values --
# follower_count 79525 (an exact integer, not the rendered "79.5K"),
# following_count, media_count, biography, city_name, external_url,
# is_private, is_verified, profile_pic_url. `profile_from()` below parses
# that object perfectly and always could; the URL simply never matched
# anything in this tuple, so it was never handed to it.
#
# The measured cost of that one missing fragment: 310 of 310 stored
# Instagram analysis rows came from the LAST-RESORT rendered-header tier
# (`sources` = dom-header on every single one), which is why followers were
# stored as rounded strings, biography was blank on 100% of rows, and the
# last-post date was missing on 30%.
#
# `web_profile_info` is kept, but it is no longer the path anything relies
# on: re-verified live on the same date, i.instagram.com AND
# www.instagram.com both answer it HTTP 429 with an empty body for every
# username, under both the Android and desktop User-Agent. It is a
# hard-throttled endpoint now, not a flaky one, and an engine that treats
# it as primary is an engine permanently running on its fallback.
PROFILE_ENDPOINTS = (
    "api/graphql",
    "graphql/query",
    "users/web_profile_info",
    "api/v1/users/",
)

# Instagram's anonymous avatar. The list now lives in shared/avatars.py,
# which carries BOTH the current asset id and the one this tuple used to
# hold on its own -- Instagram rotated the asset, so checking only the old
# id silently stopped detecting anything and every account with no picture
# was recorded as having a real one.


@dataclass
class InstagramUser:
    """One Instagram account, flattened from whichever payload shape
    found it (search result, profile-page graphql, or timeline). LINKED
    TO: the universal per-platform result type -- produced by
    `user_from_node`/`profile_from`/`web_search_users` below, consumed by
    analysis_engine.py's Scraper.fill(), the same relationship
    facebook/discovery_engine.py's `Hit` has to its own consumers."""

    entity_id: str = ""
    username: str = ""
    full_name: str = ""
    followers: Optional[int] = None
    following: Optional[int] = None
    posts: Optional[int] = None
    avatar: str = ""
    biography: str = ""
    verified: bool = False
    private: bool = False
    last_post_iso: str = ""
    category: str = ""
    external_url: str = ""
    has_highlight_reels: Optional[bool] = None
    # Instagram's only location field, and it really is published: it sits
    # on the same `data.user` object as everything else (confirmed live
    # 2026-08-22). Professional/business accounts fill it in; personal ones
    # usually leave it empty, which is why this stays an optional field
    # rather than something a missing value counts against -- see
    # shared/completeness.py::missing_fields, which never checks location
    # on any platform for exactly this reason.
    city_name: str = ""
    # Instagram's OWN answer to "does this account have a profile picture",
    # published as `has_anonymous_profile_picture` on the same `data.user`
    # object as everything else here. None means the payload did not carry
    # the field (an older shape, or a DOM-only read), never "it has one".
    # See `has_custom_pic` below for why this is the field that matters.
    anonymous_pic: Optional[bool] = None

    @property
    def url(self) -> str:
        """The canonical profile URL, built from `username` -- Instagram
        has no separate numeric-id-only URL form the way Facebook does."""
        return f"https://www.instagram.com/{self.username}/" if self.username else ""

    @property
    def has_custom_pic(self) -> Optional[bool]:
        """Does this account use a picture somebody chose? Tri-state:
        True real upload / False Instagram's anonymous avatar / None we
        could not tell -- the contract shared/models/row.py documents, and
        the reason None matters: `Row.logo_yes` renders None as "No"
        without asserting it, and `profile_repository.save()` drops None
        from its `$set`, so an unknown can never overwrite a verdict an
        earlier pass established.

        TIER 1 IS INSTAGRAM'S OWN STATEMENT, not a URL pattern. The
        profile payload carries `has_anonymous_profile_picture`, a boolean
        Instagram sets itself, and it is the only signal here that cannot
        go stale. Tier 2, the asset-id markers in shared/avatars.py, is
        kept for the paths that have no payload (the DOM header read, and
        rows stored before this field was parsed) -- but it must not be
        the primary, because it has already failed in production exactly
        once in the way it is built to fail: Instagram ROTATED the
        anonymous avatar's asset id, the list still held only the old one,
        and from that moment every account with no picture was recorded as
        having a real one. Nothing raised, nothing logged. That is what
        `has_logo` looked like until somebody noticed the cards.

        The tiers are ordered so the durable signal wins and the fragile
        one can only ever be a fallback -- so the next rotation costs a
        stale row or two rather than the whole column.
        """
        if self.anonymous_pic is True:
            return False
        if not self.avatar:
            # Nothing was read. Not a claim that there is no picture.
            return None
        if looks_like_placeholder("instagram", self.avatar):
            return False
        # A real URL, and Instagram did not call it anonymous.
        return True


def user_to_row(u: "InstagramUser", keyword: str, *, source: str = "api") -> Row:
    """An `InstagramUser` -> the shared `Row` record `Sweep.hits` now
    carries. `user_from_node()` is a GENERIC node parser -- the same
    function reads a search-result node here and a full profile-info node
    in analysis_engine.py's `fetch_via_api()` -- so this carries forward
    whatever the search response actually populated: usually just name/
    avatar/verified today (the mobile-search and web-topsearch endpoints
    are thinner than the profile-info payload), but never less than that,
    and richer if a future search response happens to embed more.

    Deliberately does NOT call the profile-info endpoint here to backfill
    followers/bio/location during discovery -- that's the trap the "One
    Pass or Two" research flagged: it's a per-profile cost, and discovery
    routinely surfaces far more candidates than an analyst approves.
    That fetch stays scoped to analysis's existing per-approved-candidate
    flow. `row.target` is seeded from the raw search term (`keyword`); a
    caller that resolves keyword-plan parents should overwrite it.
    """
    row = Row(
        url=u.url, target=keyword, entity_type="profile",
        profile_id=u.entity_id or u.username, username=u.username,
        profile_name=u.full_name or u.username,
        profile_pic_url=u.avatar, has_custom_pic=u.has_custom_pic, verified=u.verified,
        followers=u.followers, friends=u.following, bio=u.biography, location=u.city_name,
    )
    for f in ("profile_name", "profile_pic_url", "verified"):
        row.mark(f, f"discovery-search:{source}")
    for f in ("followers", "friends", "bio", "location"):
        if getattr(row, f) not in (None, ""):
            row.mark(f, f"discovery-search:{source}")
    if u.anonymous_pic is not None:
        # Instagram's own statement -- the strongest logo evidence there is
        # (shared/logo_verdict.py), so it is labelled as such.
        row.mark("logo", "api-anonymous-flag")
    return row


def probe_avatar(probe: Any, url: str) -> str:
    """Tally the avatar read and pass it straight through, so the call site
    stays a single expression inside the constructor."""
    (probe.hit if url else probe.miss)(K_AVATAR)
    return url


def _count(node: Any, *keys: str) -> Optional[int]:
    """WHAT: an integer count field, checked under each of `keys` in
    order. HOW: counts appear either as {"count": N} or as a bare integer,
    both shapes handled. LINKED TO: user_from_node() below, for followers/
    following/posts."""
    for k in keys:
        v = node.get(k) if isinstance(node, dict) else None
        if isinstance(v, dict) and isinstance(v.get("count"), int):
            return v["count"]
        if isinstance(v, int):
            return v
    return None


def _media_timestamp(d: dict) -> int:
    """The publish timestamp of a MEDIA object, or 0 if `d` is not one.

    TWO restrictions, and the first is the one that matters. The KEY must
    be one of the two Instagram puts on a post/reel itself (`taken_at`,
    `taken_at_timestamp`), so a neighbouring field that merely holds a
    Unix time is not read as a post date -- `latest_reel_media`, the
    account's newest STORY, is the dangerous one, because a story expires
    within 24h and therefore always reads as today or yesterday. The
    VALUE is then bounded to a plausible epoch range, which catches a
    malformed or sentinel number.
    """
    ts = d.get("taken_at") or d.get("taken_at_timestamp")
    if isinstance(ts, bool) or not isinstance(ts, int):
        return 0
    return ts if 1_000_000_000 < ts < 4_000_000_000 else 0


def _media_owner(d: dict) -> str:
    """The handle a media object names as its author, lowercased, or "" if
    it names none. Both shapes Instagram ships: a nested `user` object
    (timeline/feed edges) and a flat `owner` object (older GraphQL)."""
    for key in ("user", "owner"):
        obj = d.get(key)
        if isinstance(obj, dict):
            name = str(obj.get("username") or "").strip().lower()
            if name:
                return name
    return ""


def _latest_post(node: dict, posts: Optional[int] = None) -> str:
    """Newest timestamp among the profile's own recent media.

    `node` is already this profile's own record, so a media object nested
    inside it needs no separate owner check -- but it does need TWO guards
    that were missing, both of which produced a date for an account that
    has never posted:

      * `posts == 0` short-circuits. When Instagram's own record says the
        media count is zero, no timestamp anywhere inside that record can
        be a post of theirs. The profile payload still carries several --
        a highlight cover, a tagged media preview, a suggested-account
        rail -- and the newest of those is routinely today.
      * `_media_timestamp` restricts the read to the two keys that live on
        a post itself, so `latest_reel_media` (the newest STORY, which
        expires in 24h and therefore always reads as today) can no longer
        be mistaken for one.

    A missing count (`posts is None`) is NOT treated as zero: unknown is
    not "none", and the caller's later tiers are still allowed to try.
    """
    if posts == 0:
        return ""
    own = str(node.get("username") or "").strip().lower() if isinstance(node, dict) else ""
    best = 0
    for d in iter_dicts(node):
        # A media object that NAMES a different author is not this profile's
        # post: the record also carries tagged posts and suggested-account
        # previews, and a tagged post published today would otherwise become
        # "last post = today" on an account that has not posted for a year.
        # One naming nobody is kept (the node is already this profile's own).
        owner = _media_owner(d)
        if owner and own and owner != own:
            continue
        best = max(best, _media_timestamp(d))
    if not best:
        return ""
    return datetime.fromtimestamp(best, timezone.utc).date().isoformat()


# EVERY ATTRIBUTE THIS ENGINE TARGETS IN INSTAGRAM'S SEARCH PAYLOAD.
# Instagram has shipped more than one shape for the count and bio-link
# fields already (see user_from_node's own docstring), so these are probed
# for the same reason X's are: so the next rename is reported as the key
# that moved rather than as a drop in results. See shared/schema_probe.py.
K_USERS = "search.users[]"
K_USERNAME = "user.username"
K_USER_ID = "user.{id|pk|pk_id}"
K_FULL_NAME = "user.full_name"
K_AVATAR = "user.profile_pic_url"
# Probed on PRESENCE, not truth. This field is legitimately False for most
# accounts (they do have a picture), so `probe.check`'s falsy-means-missing
# rule would report a rename on every healthy profile. What we need to know
# is whether Instagram is still SHIPPING the key, because the moment it
# stops, `has_custom_pic` silently drops back to matching asset ids -- the
# tier that has already failed once (see InstagramUser.has_custom_pic).
K_ANON_PIC = "user.has_anonymous_profile_picture"


def user_from_node(node: dict, probe: Any = None) -> Optional[InstagramUser]:
    """WHAT: one `InstagramUser` out of a raw payload node (a search
    result, a profile object, or similar), or None if `node` doesn't even
    have a username. HOW: reads every field this project cares about off
    whichever of its several known key-name variants is present (Instagram
    has shipped more than one shape for follower/following/post counts and
    bio links over time). LINKED TO: the shared builder every parser below
    (iter_search_users, iter_mobile_search_users, profile_from) calls once
    it has located the right node in its own payload shape."""
    probe = probe_or_null(probe)
    if not isinstance(node, dict):
        return None
    username = node.get("username")
    if not isinstance(username, str) or not username:
        # The node exists but carries no handle: Instagram renamed the one
        # field a profile cannot be used without.
        probe.miss(K_USERNAME)
        return None
    probe.hit(K_USERNAME)
    pk = node.get("id") or node.get("pk") or node.get("pk_id") or ""
    (probe.hit if pk else probe.miss)(K_USER_ID)
    probe.check(node, "full_name", K_FULL_NAME)
    category = str(node.get("category_name") or node.get("category") or "").strip()
    external_url = str(node.get("external_url") or "").strip()
    if not external_url and isinstance(node.get("bio_links"), list) and node["bio_links"]:
        first_link = node["bio_links"][0]
        if isinstance(first_link, dict):
            external_url = str(first_link.get("url") or "").strip()
    has_highlight_reels = bool(node.get("has_highlight_reels") or node.get("highlight_reel_count"))
    anon = node.get("has_anonymous_profile_picture")
    if is_profile_record(node):
        # Probed only on the FULL profile record, never on a search-result
        # node. A search node is legitimately slim -- it carries a handle,
        # a name and a picture and nothing else -- so tallying a miss there
        # would report a healthy engine as broken on every sweep, which is
        # the one thing shared/schema_probe.py is built not to do.
        (probe.hit if isinstance(anon, bool) else probe.miss)(K_ANON_PIC)
    posts = _count(node, "edge_owner_to_timeline_media", "media_count")

    return InstagramUser(
        entity_id=str(pk),
        username=username,
        full_name=(node.get("full_name") or "").strip(),
        followers=_count(node, "edge_followed_by", "follower_count"),
        following=_count(node, "edge_follow", "following_count"),
        posts=posts,
        avatar=probe_avatar(probe, extract_instagram_hd_avatar(node)),
        biography=(node.get("biography") or "").strip(),
        verified=bool(node.get("is_verified")),
        private=bool(node.get("is_private")),
        last_post_iso=_latest_post(node, posts),
        category=category,
        external_url=external_url,
        has_highlight_reels=has_highlight_reels,
        city_name=str(node.get("city_name") or "").strip(),
        anonymous_pic=anon if isinstance(anon, bool) else None,
    )


# What separates a FULL profile record from a bare mention of an account:
# the record carries the profile's own statistics. Named here because two
# callers depend on the same answer -- `profile_from` uses it to pick the
# right node out of a payload, and `user_from_node` uses it to decide
# whether a missing field is a rename worth reporting or just a slim search
# result. They must not drift apart.
PROFILE_RECORD_KEYS = (
    "edge_followed_by",
    "follower_count",
    "edge_owner_to_timeline_media",
    "media_count",
    "biography",
)


def is_profile_record(node: Any) -> bool:
    return isinstance(node, dict) and any(k in node for k in PROFILE_RECORD_KEYS)


def profile_from(blob: Any, username: str = "") -> Optional[InstagramUser]:
    """The profile this page is about, not whoever else the payload mentions."""
    want = username.lower().strip("/")
    best: Optional[InstagramUser] = None
    for d in iter_dicts(blob):
        # a profile node is the one carrying counts, not a bare mention
        if "username" not in d or not is_profile_record(d):
            continue
        user = user_from_node(d)
        if not user:
            continue
        if want and user.username.lower() != want:
            continue
        if best is None or (user.followers is not None and best.followers is None):
            best = user
    return best


def _max_taken_at(blob: Any, want: str, *, accept_unowned: bool) -> int:
    """Newest media timestamp in `blob` that can be attributed to `want`.

    A media object that names a DIFFERENT author is always skipped. One
    that names no author at all counts only when `accept_unowned` is set,
    which is the caller's way of saying it already knows whose timeline
    this payload is.
    """
    best = 0
    for d in iter_dicts(blob):
        ts = _media_timestamp(d)
        if not ts:
            continue
        owner = _media_owner(d)
        if owner:
            if want and owner != want:
                continue
        elif not accept_unowned:
            continue
        best = max(best, ts)
    return best


# The GraphQL connection that IS a profile's own timeline. Named, because
# the substring match in PROFILE_ENDPOINTS ("api/graphql", "graphql/query")
# cannot tell that response apart from the ones the SAME endpoint serves
# for the viewer's own home feed and recommendations -- which is how
# somebody else's post, published today, became "this account's last post"
# on accounts that had never posted at all.
_TIMELINE_CONNECTION_HINT = "user_timeline"


def _own_timeline_containers(blob: Any) -> Iterator[Any]:
    """Every sub-object that Instagram itself labels a user timeline.

    Matched on the GraphQL connection's own key name
    (`xdt_api__v1__feed__user_timeline_graphql_connection`), which is the
    payload saying what it is rather than us inferring it from what it
    happens to contain.
    """
    for d in iter_dicts(blob):
        for key, value in d.items():
            if _TIMELINE_CONNECTION_HINT in key.lower():
                yield value


def timeline_latest_post(blob: Any, username: str = "") -> str:
    """Newest post date in a TIMELINE payload, as ISO. "" when there is none.

    THE GAP THIS CLOSES
        `_latest_post()` above is only ever reached from inside
        `user_from_node()`, which is only reached for a node that already
        looks like a full profile record (it must carry a follower/media
        count or a biography -- see `profile_from`'s gate). A timeline
        response carries none of those: its user objects are the slim
        `edges[].node.user` shape. So on a real profile visit the post
        timestamps were sitting in an intercepted response, fully parsed,
        and then dropped on the floor because the payload holding them
        could not pass a gate designed for a different payload.

        Measured cost: the last-post date was blank on 93 of 310 stored
        Instagram rows (30%). Confirmed live (2026-08-22): the
        `graphql/query` response for a real profile carries 12 posts under
        `data.xdt_api__v1__feed__user_timeline_graphql_connection.edges[]`,
        and this function reads 2026-08-21 off the very payload the old
        code discarded.

    WHY IT IS SCOPED BY OWNER
        That same response really does mention other accounts -- tagged
        users, co-authors and suggestions (live capture: `gautam.adani`,
        `pritiadani`, `cmo_keralam` alongside the profile's own
        `adaniparivar`). So a node counts only when its own `user.username`
        matches.

    WHY AN UNOWNED NODE IS NO LONGER ENOUGH ON ITS OWN
        This used to fall back to "the newest timestamp anywhere in the
        payload" whenever no node named an owner. That fallback is what
        produced the reported bug: TODAY'S DATE ON AN ACCOUNT WITH NO
        POSTS. `PROFILE_ENDPOINTS` matches on the substrings "api/graphql"
        and "graphql/query", and the modern web client answers a profile
        visit with several responses on those same paths -- including the
        VIEWER'S OWN home feed and recommendations, which this module's
        consumer (analysis_engine.py) has documented as firing on every
        visit since the beginning. Their media carry fresh `taken_at`
        values; their carousel children and clips sub-objects carry the
        timestamp WITHOUT a nested `user`, so they looked unowned, and the
        newest of them is by construction from today. A profile that had
        never posted therefore came back "last posted today, active" --
        confident, plausible and wrong, which is worse than blank.

        The fallback is kept only where it is actually safe: inside a
        container Instagram has NAMED as a user timeline, where an unowned
        node has nowhere else to have come from. Everywhere else, an
        unattributable timestamp now yields "" and the caller's later,
        owner-checked tiers get their turn.

    WHY max() AND NOT THE FIRST EDGE
        Instagram pins up to 3 posts to the top of a profile. Confirmed in
        the same capture: `edges[0]` was a pinned post from 2025-12-25
        while the account's real newest post (2026-08-21) sat further down.
        Taking the maximum is what survives pinning -- the same conclusion
        the grid-alt reader in analysis_engine.py reached independently.
    """
    want = (username or "").lower().strip("/")

    # Tier 1: a media object that NAMES this profile as its author.
    best = _max_taken_at(blob, want, accept_unowned=not want)

    # Tier 2: unowned media, but only inside a container the payload
    # itself labels as a user's own timeline.
    if not best and want:
        for container in _own_timeline_containers(blob):
            best = max(best, _max_taken_at(container, want, accept_unowned=True))

    if not best:
        return ""
    return datetime.fromtimestamp(best, timezone.utc).date().isoformat()


def iter_mobile_search_users(blob: Any, probe: Any = None) -> Iterator[InstagramUser]:
    """Users from a mobile search payload: `api/v1/users/search/` (`users[]`,
    each a user) or `api/v1/fbsearch/topsearch_flat/` (`list[]`, each
    `{position, user}`)."""
    probe = probe_or_null(probe)
    seen: set[str] = set()
    users: list = []
    if isinstance(blob, dict):
        if isinstance(blob.get("list"), list):
            users = [e.get("user") if isinstance(e, dict) and isinstance(e.get("user"), dict)
                     else None for e in blob["list"]]
        else:
            users = blob.get("users", []) or []
        # A 200 that parsed but carries no `users`/`list` key at all is the
        # container being renamed, not an empty search -- an empty search
        # still sends `users: []` / `list: []`.
        (probe.hit if ("users" in blob or "list" in blob) else probe.miss)(K_USERS)
    for node in users:
        if not isinstance(node, dict):
            continue
        user = user_from_node(node, probe)
        if user and user.username.lower() not in seen:
            seen.add(user.username.lower())
            yield user


def search_box_users(blob: Any) -> list[InstagramUser]:
    """Accounts from one SEARCH_BOX_QUERY response body (parsed JSON)."""
    conn = None
    if isinstance(blob, dict):
        data = blob.get("data")
        if isinstance(data, dict):
            conn = data.get("xdt_api__v1__fbsearch__topsearch_connection")
    out: list[InstagramUser] = []
    seen: set[str] = set()
    for entry in (conn or {}).get("users") or []:
        node = entry.get("user") if isinstance(entry, dict) else None
        user = user_from_node(node) if isinstance(node, dict) else None
        if user and user.username.lower() not in seen:
            seen.add(user.username.lower())
            out.append(user)
    return out


def search_box_query_text(post_data: str) -> Optional[str]:
    """The text a SEARCH_BOX_QUERY request searched for, from its form body;
    None when it cannot be read."""
    from urllib.parse import parse_qs
    try:
        variables = json.loads(parse_qs(post_data or "").get("variables", [""])[0])
        return str(variables["data"]["query"])
    except Exception:
        return None


def app_request_headers(headers: dict, ua: str = "") -> dict:
    """A search request's headers as the app variant sends them: this
    account's app User-Agent, and none of Chrome's Client Hints (an app does
    not send them). Everything else -- cookies, fetch metadata -- stays the
    browser's own. The same change `_swap_to_app_ua` makes on a route."""
    out = {k: v for k, v in headers.items()
           if not k.lower().startswith("sec-ch-ua") and k.lower() != "user-agent"}
    out["User-Agent"] = ua or MOBILE_UA
    return out


def parse_lines(text: str) -> Iterator[Any]:
    """WHAT: yields every JSON object found in `text`, tolerating both a
    single JSON document and newline-delimited JSON. HOW: tries a whole-
    text parse first (the common case for a plain API response), falls
    back to per-line parsing for a streamed response. LINKED TO: every
    caller in this file and analysis_engine.py that reads a raw HTTP/XHR
    response body -- the same shape facebook/twitter/telegram's own
    `parse_lines` functions provide for their platforms."""
    text = (text or "").strip()
    if not text:
        return
    try:
        yield json.loads(text)
        return
    except (json.JSONDecodeError, ValueError):
        pass
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                yield json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue


# Crawling / pagination

# `search_surface` is the screen the app says the search came from; the app's
# own people search sends `user_search_page`, and a request without it is one
# no real client makes. Not yet re-verified live with the parameter added --
# the sweep's own checks (non-200, `status: fail`, a missing `users` key) are
# what would say so if Instagram answered it differently.
#
# THE ENDPOINT MOVED (2026-12-09). `users/search` began answering HTTP 404
# (Instagram's "page not found" HTML) for every request, logged-in account and
# app user-agent alike -- the route is gone, not refused. Measured live the
# same day: `fbsearch/topsearch_flat` with `context=user` is still served on
# the same origin, answers a browser UA with 400 "useragent mismatch" (so the
# same app-UA rule below applies) and, with the app UA, 200 with the accounts
# under `list[].user` and the same `has_more` / `page_token` / `rank_token`
# paging. It is now the primary; `users/search` stays second in
# SEARCH_ENDPOINTS so the sweep moves back by itself if the old route returns.
MOBILE_SEARCH_API = (
    "https://i.instagram.com/api/v1/fbsearch/topsearch_flat/"
    "?query={q}&context=user&count={count}&search_surface=user_search_page"
)
LEGACY_SEARCH_API = (
    "https://i.instagram.com/api/v1/users/search/"
    "?q={q}&count={count}&search_surface=user_search_page"
)
# Tried in order on a keyword's FIRST page when the one before answers 404
# (the route does not exist); the one that answers is remembered per session.
SEARCH_ENDPOINTS = (MOBILE_SEARCH_API, LEGACY_SEARCH_API)
# Paths the app user-agent is swapped in for -- every search endpoint above.
APP_UA_ROUTES = ("**/api/v1/fbsearch/topsearch_flat/**", "**/api/v1/users/search/**")
# The same paths as plain substrings, for the browser-level rewrite
# (stealth/browser.py::Session.rewrite_requests).
APP_UA_PATHS = ("/api/v1/fbsearch/topsearch_flat/", "/api/v1/users/search/")

# The web app's own search-box query (typed into instagram.com's search
# panel): a POST to /api/graphql with this friendly name, the typed text in
# variables.data.query, and the accounts under
# data.xdt_api__v1__fbsearch__topsearch_connection.users[].user -- a handful
# per query, which is why it is cover and fallback, never the primary.
# NOT YET CHECKED LIVE (written 2026-12-09 while both test accounts were
# logged out). If these names are wrong nothing breaks: the typing still
# happens, the answer is simply not recognised, and the fallback below then
# behaves exactly as it did before (see `_type_in_search_box`).
SEARCH_BOX_QUERY = "PolarisSearchBoxRefetchableQuery"
# Results asked for per page. It was 100, a size no Instagram client asks for;
# measured, the server never filled it anyway (30-37 users came back per
# keyword), so the page size costs nothing in yield -- the rest still arrives
# through `page_token`.
SEARCH_PAGE_SIZE = 50
# Same private mobile API, one profile by exact username, analysis_engine.py
# uses this directly instead of waiting for the browser's own JS to fire it,
# which it no longer does for a logged-in view of someone else's profile
# (verified live; see analysis_engine.py's module docstring).
PROFILE_INFO_API = "https://i.instagram.com/api/v1/users/web_profile_info/?username={u}"
# This MUST stay an Instagram APP user-agent. It is not a stylistic choice
# and it is not stale -- re-verified live 2026-09-01 against
# /api/v1/users/search/?q=nasa, which answered 200 with 30 users on this
# exact string. Three rules were measured, all of them traps:
#
#   1. A BROWSER user-agent is rejected outright. Both desktop Chrome and
#      mobile Chrome return HTTP 400 {"message":"useragent mismatch"} on
#      i.instagram.com AND www.instagram.com. Anyone "modernising" this
#      constant to a current Chrome UA silently kills Instagram discovery --
#      the sweep would report 0 results as a clean success.
#
#   2. The x-ig-app-id sent alongside it must be the WEB id
#      (936619743392459), NOT the Instagram Android id (567067343352427).
#      Pairing this app UA with the "matching" Android app id returns
#      {"message":"challenge_required"} -- i.e. it asks the ACCOUNT to pass
#      a challenge, which is the one outcome worth avoiding. The mismatched-
#      looking pair is the one that works.
#
#   3. This call cannot be moved to an in-page fetch(). Doing so was
#      investigated to give it Chrome's TLS/HTTP2 fingerprint instead of the
#      Node stack ctx.request uses (the JA3 and ALPN genuinely do differ --
#      ctx.request does not even negotiate h2). It is architecturally
#      impossible: User-Agent is a forbidden header for fetch(), so an
#      in-page call cannot send an app UA and lands straight on rule 1. The
#      TLS difference is real but demonstrably NOT gating this endpoint,
#      which returns 200 over ctx.request today. ctx.request is the correct
#      tool here.
#
# Bumping the version string is safe (275.0.0.27.98 also returns 200) but
# buys nothing measured; the old build is not what would break this.
MOBILE_UA = "Instagram 219.0.0.12.117 Android (29/10; 480dpi; 1080x2151; OnePlus; GM1913; OnePlus7Pro; qcom; en_US; 314660328)"

# ONE PHONE PER ACCOUNT, NOT ONE PHONE FOR EVERY ACCOUNT (added 2026-11-18).
# Every pooled account used to claim the identical device from one IP -- a
# cluster marker on its own. Each account now gets a device from this list,
# chosen by a stable hash of its Instagram user id, so the SAME account is
# always the same phone (a device that changes between runs is a signal too)
# and different accounts differ. Only the device part varies: the app build
# and version code stay the pair measured live above. The first entry is the
# original string, so an account it hashes to sees no change at all.
_APP_PREFIX = "Instagram 219.0.0.12.117 Android "
_APP_SUFFIX = "; en_US; 314660328)"
APP_DEVICES = (
    "(29/10; 480dpi; 1080x2151; OnePlus; GM1913; OnePlus7Pro; qcom",
    "(30/11; 420dpi; 1080x2186; samsung; SM-G991B; o1s; exynos2100",
    "(30/11; 440dpi; 1080x2138; Google/google; Pixel 5; redfin; redfin",
    "(29/10; 420dpi; 1080x2094; samsung; SM-A515F; a51; exynos9611",
    "(30/11; 440dpi; 1080x2179; Xiaomi; M2101K9AG; renoir; qcom",
)


def app_ua_for(account_key: str) -> str:
    """This account's app User-Agent: stable per account, MOBILE_UA when the
    account cannot be identified."""
    key = (account_key or "").strip()
    if not key:
        return MOBILE_UA
    import hashlib
    i = int(hashlib.sha256(key.encode("utf-8")).hexdigest(), 16) % len(APP_DEVICES)
    return _APP_PREFIX + APP_DEVICES[i] + _APP_SUFFIX

# Fallback page budget, used only when the caller configured no `max_pages`
# of its own. A bound is needed either way: the loop below advances on a
# `page_token` the API hands back, and a token that never stops coming
# would otherwise sweep one keyword forever. Every other platform's engine
# reads this cap from DiscoveryOptions rather than hardcoding it, and this
# one now does too, so a client asking for more depth actually gets it
# instead of being silently held at ten pages.
#
# Four, not ten: up to 200 candidates per keyword, and every search request
# is one more against the same account's budget. A keyword that still has
# results after DEFAULT_MAX_PAGES pages ends `cap:pages` -- reported as truncated, never
# as "reached the end" -- so the cut is visible, not silent.
#
# NO CAP (user decision, 2026-11-18): 0 = page each keyword until Instagram
# has nothing more -- no next token (`exhausted`), a token that cannot
# advance (`cap:pages`), or a later page that adds nobody (`no-new-results`).
# Those three stops are what keep the loop finite now. A caller that sets
# its own `max_pages` still gets exactly that many.
DEFAULT_MAX_PAGES = 0


# Secondary endpoint fallback
# The sweep above talks to Instagram's private MOBILE search API. That is
# fast and field-rich, and it is also a single point of failure: the
# endpoint answers 403 for a session Instagram dislikes, and a shape change
# to `users[].user` would leave `by_name` empty. Either way the sweep
# reports 0 results as a clean success.
#
# The fallback is a DIFFERENT endpoint, not the rendered page. A DOM
# fallback was tried first and rejected on evidence: Instagram's web search
# is a slide-out panel in an SPA, the /explore/search/keyword/ URL renders
# no results at all when loaded directly (verified live, it returns only
# nav chrome), and the only "profiles" a DOM scrape found were the logged-in
# user's own account and a "popular" nav link. A fallback that invents
# results is worse than no fallback, because those rows reach an analyst's
# queue as real findings.
#
# `web/search/topsearch` is the web client's own endpoint: a separate path
# on Instagram's side, so it survives the mobile one being refused or
# reshaped, and it returns the same well-formed `users[]` structure.
WEB_SEARCH_API = "https://www.instagram.com/web/search/topsearch/?query={q}"


async def web_search_users(ctx, keyword: str, timeout_s: int = 45, *, get=None,
                           typed: Optional[list] = None) -> list[InstagramUser]:
    """The web client's search, as the fallback when the mobile API produced
    nothing (see Discovery.sweep).

    `typed` (2026-12-09): the accounts Instagram's own search box returned
    when the sweep typed the keyword into it (`Discovery._type_in_search_box`).
    When given, that IS the answer and no request is made: the old
    `/web/search/topsearch/` endpoint below answers 404 for everyone now, so
    calling it only added a not-found request a real browser never sends.

    `get` is Discovery._get: the request then goes out from the account's own
    instagram.com tab with the BROWSER's user-agent -- this is the web
    client's own endpoint and answers a browser normally (measured 200), so
    there is nothing to disguise. Without it (a direct caller, a test) the
    old context HTTP client is used."""
    if typed is not None:
        return list(typed)
    if get is not None:
        res = await get(WEB_SEARCH_API.format(q=quote(keyword)),
                        {"x-ig-app-id": "936619743392459", "accept": "application/json"})
    else:
        res = await ctx.request.get(
            WEB_SEARCH_API.format(q=quote(keyword)),
            headers={
                "User-Agent": MOBILE_UA,
                "x-ig-app-id": "936619743392459",
                "accept": "application/json",
            },
            timeout=timeout_s * 1000,
        )
    if res.status != 200:
        # surfaced by run_strategies as this strategy's failure, with this
        # line as the blame site
        raise RuntimeError(f"web/search/topsearch returned HTTP {res.status}")

    data = json.loads(await res.text())
    users: list[InstagramUser] = []
    seen: set[str] = set()
    # the envelope nests the account under `user`; tolerate both shapes so a
    # future flattening does not break this the way it broke the mobile one
    for entry in data.get("users") or []:
        u = entry.get("user") if isinstance(entry, dict) else None
        u = u if isinstance(u, dict) else entry
        if not isinstance(u, dict):
            continue
        username = (u.get("username") or "").strip()
        if not username or username.lower() in seen:
            continue
        seen.add(username.lower())
        anon = u.get("has_anonymous_profile_picture")
        users.append(InstagramUser(
            entity_id=str(u.get("pk") or u.get("id") or ""),
            username=username,
            full_name=(u.get("full_name") or "").strip(),
            avatar=extract_instagram_hd_avatar(u),
            verified=bool(u.get("is_verified")),
            private=bool(u.get("is_private")),
            # Instagram's own no-picture flag, which this fallback path used
            # to drop -- leaving the verdict to asset-id markers, the tier
            # that has already gone stale once.
            anonymous_pic=anon if isinstance(anon, bool) else None,
        ))
    return users


# THE SEARCH GOES OUT THROUGH CHROME'S OWN NETWORK STACK.
#
# What Instagram saw before 2026-09-24, for every search: the account's web
# session cookie, sent by Playwright's APIRequestContext -- a separate HTTP
# client with its own TLS handshake, no HTTP/2 and none of the browser's
# fetch metadata -- claiming to be an Android app. So one login was used by
# desktop Chrome (every page view) and, in between, by a client whose
# network fingerprint matched neither Chrome nor any Android app. That is
# the shape of a stolen session cookie being replayed by a script.
#
# Now the request is a same-origin fetch() made INSIDE an instagram.com tab
# of the account's own browser, so the TLS/HTTP-2 fingerprint, cookie jar,
# device cookies and fetch metadata are exactly those of every other request
# the session makes. Only the User-Agent is swapped, for this one URL, by a
# route on that tab -- fetch() cannot set it, and the endpoint answers a
# browser UA with 400 "useragent mismatch" (rule 1 above). Client Hints are
# dropped from the same request, since an app does not send them.
#
# WHY NOT THE WEB CLIENT'S OWN SEARCH INSTEAD. Measured live 2026-09-24: the
# search box on instagram.com (PolarisSearchBoxRefetchableQuery) and
# /api/v1/web/search/topsearch/ both return FIVE accounts per keyword; this
# endpoint returned 37 and 34 for the same two keywords. Switching would
# have dropped ~85% of the candidates -- a coverage loss the pipeline does
# not accept. Through the browser stack it returned the same 37.
#
# Falls back to the old APIRequestContext call if the tab path fails for a
# reason that is not an HTTP answer (a crash, a navigation that did not
# land), so a browser hiccup can never cost a keyword its search.
_JS_PAGE_GET = r"""async ([url, headers]) => {
  const r = await fetch(url, {credentials: 'include', headers});
  return {status: r.status, text: await r.text()};
}"""


class _PageResponse:
    """The two things the sweep reads off a response, from an in-page fetch."""

    def __init__(self, status: int, body: str):
        self.status = status
        self._body = body

    async def text(self) -> str:
        return self._body


async def _page_gap(options) -> None:
    """Wait between two result pages: a jittered gap, interruptible.

    Sliced rather than one sleep so a Stop lands within a fifth of a second
    (the same reasoning as stealth/human.py::Human.sleep) -- the gap at the
    high stealth level is long enough that a flat sleep would hold a cancelled
    sweep for several seconds per page."""
    # Scaled by the pacing governor, like every other gap that goes through
    # the browser session (stealth/browser.py): 1.0 while the platform is
    # happy, up to 8x after it pushed back, so a throttled sweep slows down
    # instead of paging at full speed into the same refusal.
    wait = stealth_levels.jittered(stealth_levels.value("instagram", "page_gap", 4.5))
    wait *= max(1.0, governor_for("instagram").gap_multiplier())
    deadline = time.monotonic() + wait
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or cancelled(options):
            return
        await asyncio.sleep(min(0.2, remaining))


async def _close_quietly(page) -> None:
    """Close a Playwright page, never raising (it may already be gone)."""
    if page is None:
        return
    try:
        await page.close()
    except Exception:
        pass


async def _swap_to_app_ua(route, ua: str = MOBILE_UA) -> None:
    """Route handler: this request, and only this one, goes out with the
    app User-Agent (`ua`, this account's own -- see `app_ua_for`) and without
    Chrome's Client Hints. Everything else about it -- TLS, HTTP/2, cookies,
    fetch metadata -- is the browser's own."""
    try:
        headers = {k: v for k, v in route.request.headers.items()
                   if not k.lower().startswith("sec-ch-ua")}
        headers["user-agent"] = ua or MOBILE_UA
        await route.continue_(headers=headers)
    except Exception:
        try:
            await route.continue_()
        except Exception:
            pass


# WHEN INSTAGRAM SAYS "SLOW DOWN" OR "WE SUSPECT AUTOMATION", STOP ASKING.
#
# What the sweep used to do with a `feedback_required` / "please wait a few
# minutes" / "we suspect automated behavior" answer: fire the web search on
# the SAME account a moment later, clear the warning because the web leg
# answered, report the keyword as covered, and move on to the next keyword
# after the ordinary gap. So the one moment Instagram had just told this
# account it was being watched, it got two more requests per keyword, for
# every keyword left in the queue -- the textbook way a soft warning becomes
# an "automated behaviour" flag on the account.
#
# Now a THROTTLED or CHALLENGED answer ends the sweep there: no web fallback,
# and the stop code is the one `classify_failure` turns into a session verdict
# (rate_limited -> graduated cooldown; checkpoint -> out of rotation until a
# person looks). The runner then rests the account and re-owes the keyword,
# so coverage is deferred, never silently traded for 5 shallow results.
# EXPIRED (a bare 403, login_required) keeps the old path: that answer is
# about the cookies, not the pace, and the web leg is what proves which.
_STOP_ASKING = (THROTTLED, CHALLENGED)


def _pushback_error(stop: str, status: int, sig: Signal) -> str:
    """The sweep's error text for a pushback stop. Leads with the stop code
    itself so `classify_failure` reads the verdict from our own vocabulary,
    not from whichever phrase Instagram happened to use this time."""
    return f"{stop}: instagram mobile search answered HTTP {status} with a {sig.kind} signal ({sig.reason})"


@dataclass
class Sweep:
    """One keyword's search sweep, and how it ended. LINKED TO: built and
    returned by Discovery.sweep() below; the facebook/twitter/telegram/
    tiktok/youtube discovery engines each define their own Sweep with the
    same shape (hits, pages, stopped, complete, source, extraction) --
    there is no shared base class, each platform's own completeness
    signals and pagination model differ enough that a shared type would
    be mostly unused fields."""

    keyword: str
    tab: str = "people"
    hits: list[Row] = field(default_factory=list)
    users: list[InstagramUser] = field(default_factory=list)
    pages: int = 0
    stopped: str = ""
    complete: bool = False
    seconds: float = 0.0
    error: str = ""
    # Where in OUR code the sweep failed, when it raised -- see
    # shared/diagnostics.py::where. Blank for a sweep that ended itself.
    where: str = ""
    # "api" normally; "web-api" when the private mobile endpoint refused us
    # or stopped being parseable and the web client's endpoint stood in;
    # "hikerapi" when the paid vendor answered instead of an account
    # (vendor_search.py) -- provenance, so logs and telemetry say which
    source: str = "api"
    # WHICH TARGETED ATTRIBUTES THE PLATFORM STILL SERVES: {key: [hits,
    # misses]}, from shared/schema_probe.py. Carried on the Sweep so the
    # runner can fold it into the rolling telemetry, which is what lets an
    # alert name the exact renamed key instead of reporting a mystery drop.
    schema: dict = field(default_factory=dict)

    def summary(self) -> str:
        """One-line log form. Names `source` whenever it is not the
        preferred API tier, so a silent slide down the fallback chain
        shows up in the logs instead of passing as a normal result."""
        base = f"{len(self.hits)} hits, {self.pages} responses, {self.stopped}"
        return f"{base}, via {self.source}" if self.source != "api" else base


class Discovery:
    """Runs keyword sweeps against Instagram's private mobile search API.

    LINKED TO: `discovery_path` in backend/platforms/registry.py names
    this class (loaded dynamically, by import path string), and
    backend/services/discovery_service.py is the actual caller.
    """

    def __init__(self, args, ctx, *, vendor: Optional[bool] = None):
        """`args` is a DiscoveryOptions-shaped object (scan_options.py)
        carrying pacing/cap knobs; `ctx` is the already-started Playwright
        BrowserContext (stealth/browser.py::Session.start()) this class
        issues raw API requests through via `ctx.request`.

        `vendor=True` sends every search to the paid vendor instead
        (vendor_search.py) and `ctx` is then None -- the discovery runner
        passes it when it started no browser because the vendor is
        configured. None (every other caller) asks the settings, so a caller
        that knows nothing about vendors gets whichever path is configured."""
        self.a = args
        self.ctx = ctx
        # One instagram.com tab per session, reused for every keyword --
        # see `_search_tab` and the note above `_JS_PAGE_GET`.
        self._tab = None
        self._ua = ""                     # this account's app UA, see _app_ua
        self._endpoint = 0                # index into SEARCH_ENDPOINTS that answers
        self._native_ua = False           # app UA swapped in the browser, not a route
        self._typing_failed = 0           # search-box typing failures in a row
        from backend.platforms.instagram import vendor_search
        self.vendor = vendor_search.active() if vendor is None else bool(vendor)

    async def _search_tab(self):
        """The instagram.com tab the searches are made from, opened on first
        use (landing on the home feed, like a person) and reused after.
        None when it cannot be had -- the caller falls back."""
        if self._tab is not None:
            try:
                if not self._tab.is_closed():
                    return self._tab
            except Exception:
                pass
            self._tab = None
        tab = None
        try:
            tab = await self.ctx.new_page()
            ua = await self._app_ua()
            # THE SWAP HAPPENS IN THE BROWSER'S OWN REQUEST FILTER when it can
            # (see Session.rewrite_requests): a route here switched the HTTP
            # cache off for this tab, so every load re-downloaded Instagram's
            # scripts. The route stays as the fallback, unchanged.
            if not self._native_ua:
                owner = getattr(self.ctx, "_bi_session", None)
                try:
                    self._native_ua = bool(owner is not None and await owner.rewrite_requests(
                        APP_UA_PATHS, functools.partial(app_request_headers, ua=ua)))
                except Exception:
                    self._native_ua = False
            if not self._native_ua:
                handler = (_swap_to_app_ua if ua == MOBILE_UA
                           else functools.partial(_swap_to_app_ua, ua=ua))
                for pattern in APP_UA_ROUTES:
                    await tab.route(pattern, handler)
            await tab.goto("https://www.instagram.com/", wait_until="domcontentloaded",
                           timeout=self.a.timeout * 1000)
            # THIS IS THE WARM-UP, AND THE ONLY ONE. Session._warmup used to
            # open the same home feed in a throwaway tab a few seconds
            # earlier, so an Instagram sweep loaded instagram.com twice in
            # quick succession -- a pattern no person produces. The session's
            # own warm-up is skipped for Instagram discovery (see
            # InstagramSession.WARMUP_BY_ENGINE) and its dwell and one wheel
            # tick happen here instead, on the tab the searches are made
            # from, so the token exchange it exists for still takes place.
            # Best effort and never fatal: a courtesy must not fail a search.
            try:
                if not cancelled(self.a):
                    await asyncio.sleep(random.uniform(2.0, 3.8))
                    await tab.mouse.wheel(0, random.randint(150, 320))
                    await asyncio.sleep(random.uniform(0.8, 1.5))
            except Exception:
                pass
            self._tab = tab
            return tab
        except Exception:
            # The tab opened but never became usable (the route or the home
            # feed failed): close it, or every retry leaves another blank
            # instagram.com tab open for the rest of the session.
            await _close_quietly(tab)
            return None

    async def _app_ua(self) -> str:
        """This account's app User-Agent (see `app_ua_for`), keyed on the
        `ds_user_id` cookie -- the account's own Instagram id. Read once per
        session; MOBILE_UA when the cookie cannot be read."""
        if getattr(self, "_ua", None):
            return self._ua
        uid = ""
        try:
            for c in await self.ctx.cookies("https://www.instagram.com"):
                if c.get("name") == "ds_user_id":
                    uid = str(c.get("value") or "")
                    break
        except Exception:
            uid = ""
        self._ua = app_ua_for(uid)
        return self._ua

    async def _type_in_search_box(self, keyword: str) -> Optional[list[InstagramUser]]:
        """Type `keyword` into instagram.com's own search box, like a person,
        and return the accounts the box showed (None when typing was skipped
        or did not work).

        WHY (2026-12-09). The deep search is an app-style API call made from a
        web session. Alone, it is a session that "searches" hundreds of times
        and never once uses the search box -- no typeahead query, none of the
        UI events the web app logs around one. Typing first makes each deep
        search sit behind the ordinary web search a person makes for the same
        word, at the same moment. Costs about three seconds, taken out of the
        pause between keywords (stealth/levels.py), so the speed is unchanged.
        The box's five accounts are kept as the fallback when the deep search
        fails, replacing the dead /web/search/topsearch/ request.

        Best effort, never fatal: any failure returns None and the deep search
        runs exactly as before. After three failures in a row (Instagram
        reshaped its page) it stops trying for the session and says so once."""
        from backend.config.settings import settings
        if not getattr(settings, "instagram_search_box_typing", True) or self._typing_failed >= 3:
            return None
        tab = await self._search_tab()
        if tab is None or not hasattr(tab, "get_by_placeholder"):
            return None
        want = keyword.strip().lower()
        bodies: list[str] = []

        async def _capture(resp) -> None:
            try:
                req = resp.request
                if "/api/graphql" not in resp.url:
                    return
                if (req.headers.get("x-fb-friendly-name") or "") != SEARCH_BOX_QUERY:
                    return
                if (search_box_query_text(req.post_data or "") or "").strip().lower() != want:
                    return
                bodies.append(await resp.text())
            except Exception:
                pass

        def _listener(resp) -> None:
            asyncio.ensure_future(_capture(resp))

        tab.on("response", _listener)
        try:
            box = tab.get_by_placeholder("Search").first
            if not await box.is_visible():
                await tab.get_by_role("link", name="Search").first.click(timeout=5000)
                await asyncio.sleep(random.uniform(0.9, 1.6))
            # force: the panel lays a button over the input until it is focused
            await box.click(timeout=5000, force=True)
            await tab.keyboard.press("Control+A")
            await tab.keyboard.press("Backspace")
            for ch in keyword:
                await tab.keyboard.type(ch)
                await asyncio.sleep(random.uniform(0.07, 0.21))
            deadline = time.monotonic() + 4.0
            while not bodies and time.monotonic() < deadline and not cancelled(self.a):
                await asyncio.sleep(0.2)
        except Exception as e:
            self._typing_failed += 1
            if self._typing_failed == 3:
                from backend.shared.logging import get_logger as _gl
                _gl("instagram").warning(
                    f"instagram: typing into the search box failed 3 times in a row "
                    f"({type(e).__name__}: {str(e)[:120]}) -- deep search continues "
                    f"without it for this session")
            return None
        finally:
            try:
                tab.remove_listener("response", _listener)
            except Exception:
                pass
        self._typing_failed = 0
        if not bodies:
            # Typed, but no answer was recognised: None, never [] -- an empty
            # list here would be taken by the fallback as "Instagram's own
            # search found nobody", a clean zero nobody measured.
            return None
        users: list[InstagramUser] = []
        for body in bodies:
            try:
                users = search_box_users(json.loads(body)) or users
            except Exception:
                continue
        return users

    async def _logged_out(self) -> bool:
        """True only when the browser's cookie jar was read and it holds no
        `sessionid` for instagram.com -- Instagram deletes that cookie when it
        logs an account out. A jar that cannot be read is NOT taken as
        logged out: the caller then keeps the ordinary broken-search path,
        which leaves the keyword owed anyway."""
        try:
            jar = await self.ctx.cookies("https://www.instagram.com")
        except Exception:
            return False
        if not isinstance(jar, list):
            return False
        return not any(c.get("name") == "sessionid" and c.get("value")
                       for c in jar if isinstance(c, dict))

    async def _tab_warning(self) -> Optional[Signal]:
        """The warning Instagram is showing ON the search tab, or None.

        THE GAP THIS CLOSES (2026-11-18). Every other platform reads the
        popup Meta puts over a page ("We suspect automated behavior...");
        Instagram discovery never did. Its searches are API calls, and the API
        can keep answering 200 while the tab the account browses from shows
        the warning -- so the sweep carried on, keyword after keyword, on an
        account Instagram had just warned. Also catches the tab having been
        sent to a challenge or suspension page.

        One `evaluate`, no network request. A tab that cannot be had or read
        is "no warning" -- the response checks still get their turn."""
        tab = None
        try:
            tab = await self._search_tab()
        except Exception:
            return None
        if tab is None:
            return None
        try:
            url = str(getattr(tab, "url", "") or "")
        except Exception:
            url = ""
        path = url.lower()
        if "/challenge" in path or "/accounts/suspended" in path or "/checkpoint" in path:
            return Signal(CHALLENGED, f"the search tab was sent to {url}")
        try:
            from backend.shared.warning_dialog import dialog_warning
            return await dialog_warning(tab)
        except Exception:
            return None

    async def _get(self, url: str, headers: dict):
        """GET `url` through the session's own browser (see the note above
        `_JS_PAGE_GET`), falling back to the context's HTTP client only if
        the browser path itself fails."""
        tab = await self._search_tab()
        if tab is not None:
            same_origin = url.replace("https://i.instagram.com", "").replace(
                "https://www.instagram.com", "")
            browser_headers = {k: v for k, v in headers.items() if k.lower() != "user-agent"}
            try:
                try:
                    res = await tab.evaluate(_JS_PAGE_GET, [same_origin, browser_headers],
                                             isolated_context=False)
                except TypeError:
                    res = await tab.evaluate(_JS_PAGE_GET, [same_origin, browser_headers])
                return _PageResponse(int(res.get("status") or 0), res.get("text") or "")
            except Exception:
                # Dropped, so it must be closed too -- forgetting a tab is
                # not closing it.
                await _close_quietly(self._tab)
                self._tab = None
        return await self.ctx.request.get(url, headers=headers, timeout=self.a.timeout * 1000)

    async def sweep(self, keyword: str, tab: str = "people", on_progress=None) -> Sweep:
        """One keyword, start to finish -- the counterpart to
        facebook/discovery_engine.py's Discovery.sweep(), but page-token
        paginated over a direct API call instead of scroll-paginated over
        a browser page (see this module's own top docstring for why: a
        spoofed-UA request to Instagram's mobile search endpoint, not a
        rendered page visit).

        WHAT IT RETURNS: a `Sweep` carrying every hit found, which
        completeness signal stopped it (exhausted / cap:pages / http-NNN /
        error), and the extraction chain's own record of which API
        answered (api:mobile-topsearch or the api:web-topsearch fallback).

        HOW, roughly in order:
          1. Page through SEARCH_ENDPOINTS (topsearch_flat first) up to `max_pages` times (or
             DEFAULT_MAX_PAGES), following `page_token`/`rank_token`,
             absorbing new users into `by_name` until the API says
             `has_more: false` with no next token, or the page budget
             runs out (marked incomplete, not silently "done").
          2. Run the extraction chain (mobile API result first, the web
             client's own search endpoint as fallback -- see
             `run_strategies` in shared/extraction.py) to decide the
             final user list and record which one actually produced it.
          3. Build `Hit`s from the winning user list.

        LINKED TO: called by `run()` below (one call per keyword).

        NO ACCOUNT AT ALL when the vendor is on (`self.vendor`): the whole
        keyword goes to vendor_search.sweep, which returns this same Sweep
        shape with `source = "hikerapi"`. None of the steps above run --
        no tab, no app user-agent, no pacing governor, no web fallback
        (that fallback is a logged-in browser call too).
        """
        if getattr(self, "vendor", False):
            from backend.platforms.instagram import vendor_search
            return await vendor_search.sweep(keyword, tab, self.a, on_progress)

        out = Sweep(keyword=keyword, tab=tab)
        if not isinstance(getattr(self, "_endpoint", None), int):
            self._endpoint = 0
        # One tally per sweep of which targeted attributes Instagram still
        # serves -- see shared/schema_probe.py.
        probe = SchemaProbe()
        started = time.time()
        by_name: dict[str, InstagramUser] = {}

        page_token = None
        rank_token = None
        # How many users have already been handed to `on_progress` -- the
        # same insertion-ordered slicing X's `_emit` uses, so what streams is
        # always a prefix of what the finished sweep returns.
        notified = 0
        # Set when Instagram told this account to slow down or that it looks
        # automated -- see _STOP_ASKING. Ends the sweep with no fallback.
        pushed_back = False

        async def _emit() -> None:
            """Hand the caller every user found since the last call.

            Instagram's results used to land only when the WHOLE keyword
            finished -- up to ten pages with a 2.5s pause between each -- so
            an analyst watching the grid saw nothing for that long and then
            everything at once. Capped exactly like the final trim, and a
            broken callback never aborts the sweep."""
            nonlocal notified
            if on_progress is None:
                return
            users = list(by_name.values())
            if self.a.max_results:
                users = users[: self.a.max_results]
            fresh = users[notified:]
            if not fresh:
                return
            notified = len(users)
            rows = [user_to_row(u, keyword, source=out.source) for u in fresh if u.url]
            if not rows:
                return
            try:
                res = on_progress(len(users), out.pages, rows)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass

        try:
            # LOOK AT THE TAB BEFORE ASKING ANYTHING (see `_tab_warning`). A
            # warning showing means no request is sent for this keyword; it
            # ends as a pushback stop, so the runner rests the account and
            # the keyword stays owed.
            warn = await self._tab_warning()
            if warn is not None and warn.kind in _STOP_ASKING:
                pushed_back = True
                out.stopped = STOP_CODE[warn.kind]
                out.error = (f"{out.stopped}: instagram showed a warning on the search "
                             f"tab ({warn.kind}: {warn.reason})")
                try:
                    governor_for("instagram").record(warn)
                except Exception:
                    pass

            # THE PERSON-SHAPED SEARCH FIRST (see `_type_in_search_box`).
            typed = None
            if not pushed_back:
                typed = await self._type_in_search_box(keyword)

            max_pages = int(getattr(self.a, "max_pages", 0) or 0) or DEFAULT_MAX_PAGES
            pages = (range(max_pages) if max_pages > 0 else itertools.count())
            for page_no in (() if pushed_back else pages):
                if cancelled(self.a):
                    out.stopped = "cancelled"
                    break
                headers = {
                    "User-Agent": await self._app_ua(),
                    "x-ig-app-id": "936619743392459",
                    "accept": "application/json",
                }
                while True:
                    url = SEARCH_ENDPOINTS[self._endpoint].format(
                        q=quote(keyword), count=SEARCH_PAGE_SIZE)
                    # ENCODED: these are opaque base64-ish tokens, and a `+`,
                    # `/` or `=` left raw is rewritten in transit -- the next
                    # page then silently comes back wrong or empty.
                    if page_token:
                        url += f"&page_token={quote(str(page_token), safe='')}"
                    if rank_token:
                        url += f"&rank_token={quote(str(rank_token), safe='')}"
                    res = await self._get(url, headers)
                    # A 404 on the first page means this ROUTE is gone (see
                    # SEARCH_ENDPOINTS), not that the account was refused:
                    # move to the next endpoint and remember it.
                    if (res.status == 404 and page_no == 0 and not page_token
                            and self._endpoint + 1 < len(SEARCH_ENDPOINTS)):
                        from backend.shared.logging import get_logger as _gl
                        _gl("instagram").warning(
                            f"instagram: search endpoint {url.split('?')[0]} answered 404 -- "
                            f"trying {SEARCH_ENDPOINTS[self._endpoint + 1].split('?')[0]}")
                        self._endpoint += 1
                        continue
                    break

                if res.status != 200:
                    out.stopped = f"http-{res.status}"
                    # READ WHAT THE REFUSAL SAYS. A bare 400 used to classify
                    # as nothing, yet Instagram answers a wrong client pairing
                    # or a challenge with a 400 whose body names it
                    # (`challenge_required`). Cheap -- it is a small error
                    # body -- and wrapped so a body that cannot be read costs
                    # only the extra detail, never the sweep.
                    try:
                        err_body = (await res.text())[:2000]
                    except Exception:
                        err_body = ""
                    sig = note_response("instagram", res.status, err_body)
                    if sig.kind in _STOP_ASKING:
                        pushed_back = True
                        out.stopped = STOP_CODE[sig.kind]
                        out.error = _pushback_error(out.stopped, res.status, sig)
                    elif sig.is_pushback or sig.kind == UNKNOWN:
                        out.error = f"{sig.kind}: {sig.reason}"
                    break

                text = await res.text()
                data = json.loads(text)
                # A 200 whose body says it FAILED is a soft block, not an
                # empty search: Instagram answers a throttled or challenged
                # session with {"status": "fail", "message": ...} and no
                # `users`. Without this it paged to `exhausted` -- complete,
                # satisfied, zero results -- for a keyword that was never
                # really answered.
                if isinstance(data, dict) and data.get("status") not in (None, "ok"):
                    sig = note_response("instagram", 200, text[:2000])
                    if sig.kind in _STOP_ASKING:
                        pushed_back = True
                        out.stopped = STOP_CODE[sig.kind]
                        out.error = _pushback_error(out.stopped, 200, sig)
                    else:
                        out.stopped = "http-200-status-" + str(data.get("status"))
                        out.error = str(data.get("message") or data.get("status"))[:200]
                    break

                new_users = 0
                seen_users = 0
                for user in iter_mobile_search_users(data, probe):
                    seen_users += 1
                    if user.username.lower() not in by_name:
                        by_name[user.username.lower()] = user
                        new_users += 1
                # The body is read only when it carried no users and is small:
                # a real results page can quote any words (a username can be
                # "captcha"), an error body cannot be mistaken for one.
                note_response(
                    "instagram", 200,
                    text if (seen_users == 0 and len(text) < 4000) else None,
                )

                if new_users > 0:
                    out.pages += 1
                    await _emit()

                # topsearch_flat ANSWERS "NOBODY" WITH has_more STILL TRUE.
                # Measured live 2026-12-09: a keyword with no accounts gets
                # `status: ok, list: []` plus `has_more: true` and a fresh
                # page_token, page after page -- where users/search said
                # `has_more: false`. Read as before, every no-match keyword
                # ended `empty-unconfirmed` and stayed owed forever. A first
                # page that says `ok` with an empty list is the platform's
                # answer, exactly what users/search's empty page was; it is
                # filed `exhausted`, and the pushback check below still turns
                # it back into `empty-unconfirmed` while Instagram is
                # throttling this account.
                if (page_no == 0 and seen_users == 0 and isinstance(data, dict)
                        and data.get("status") == "ok" and isinstance(data.get("list"), list)):
                    out.stopped = "exhausted"
                    out.complete = True
                    break

                if self.a.max_results and len(by_name) >= self.a.max_results:
                    # Stop the instant the caller's own cap is satisfied --
                    # same "cap:results" vocabulary the other platforms use
                    # for this. Deliberately checked before computing the
                    # next page_token/has_more and before the 2.5s pacing
                    # sleep below: this used to be untested (max_pages alone
                    # bounded the loop, defaulting to 10 full pages of up to
                    # 100 users each regardless of any configured cap), so a
                    # keyword capped at 5 results still ran up to 1,000
                    # fetched users and ~22.5s of unconditional sleeps.
                    out.stopped = "cap:results"
                    break

                # Check for pagination
                has_more = data.get("has_more")
                prev_cursor = (page_token, rank_token)
                rank_token = data.get("rank_token")
                page_token = data.get("page_token") or data.get("next_max_id")

                if not has_more and not page_token:
                    out.stopped = "exhausted"
                    out.complete = True
                    break

                # A CURSOR THAT CANNOT ADVANCE IS NOT "MORE RESULTS". `has_more`
                # with no page token to ask with, or the very same cursor
                # coming back, used to re-send the identical request until
                # `max_pages` ran out -- up to ten copies of one call, which
                # is exactly what a script does, and the log counted only
                # pages that added users so the repetition was invisible.
                # Stopped as a page-budget stop: what was fetched stands, and
                # the sweep says it did not reach the end.
                if not page_token or (page_token, rank_token) == prev_cursor:
                    out.stopped = "cap:pages"
                    out.complete = False
                    break

                # A LATER PAGE THAT ADDS NOBODY IS THE END. Instagram keeps
                # handing back `has_more` and a fresh token long after the
                # results stop changing: measured 2026-11-12, "Gulf Cryo"
                # took six requests for nine accounts, and "GulfCryo" six for
                # three. Every one of those extra requests was one more
                # search on the account for nothing -- and because the loop
                # then ran out of pages it was filed `cap:pages`, TRUNCATED,
                # which owed the keyword and sent it straight back to be
                # searched again (three times in twelve minutes that day).
                # Stopped here, as satisfied: the results are the results.
                # The FIRST page is left alone -- an empty first page is
                # `no-results` or a soft block, and both are decided above.
                #
                # ...BUT ONLY WHEN SOMEBODY WAS FOUND. Two empty pages in a
                # row (the first offering `has_more` and a token anyway) is
                # what a soft block looks like, not a confirmed "nobody":
                # it used to close the keyword as satisfied with zero
                # results. Now it is `empty-unconfirmed` -- the web fallback
                # below gets a chance, and if that is empty too the keyword
                # stays owed.
                if page_no > 0 and new_users == 0:
                    if by_name:
                        out.stopped = "no-new-results"
                        out.complete = True
                    else:
                        out.stopped = "empty-unconfirmed"
                        out.complete = False
                    break

                # Respect limits between pages. NOT a fixed number: the same
                # gap between every page of every keyword is the metronome a
                # rate model finds first. Drawn around the stealth level's
                # median (2.5s standard, 6s high), and cut short by a Stop.
                await _page_gap(self.a)

            if not out.stopped:
                # Ran the whole page budget without the API ever saying it
                # had run out (`has_more` false / no next token): there are
                # more results we did not fetch. This is INCOMPLETE, and
                # saying so is the entire point -- `_sweep_platform`'s
                # incomplete accounting (services/discovery_service.py)
                # reads exactly this flag to decide whether to warn the
                # analyst, so marking a truncated sweep complete was the one
                # place this engine reported "we reached the end" about
                # results it had never asked for. Uses the same "cap:pages"
                # vocabulary every other platform's engine already emits for
                # the identical outcome; no token in it is session-shaped, so
                # shared/resilience.py::classify_failure correctly leaves the
                # session pool alone.
                out.stopped = "cap:pages"
                out.complete = False

            # DID INSTAGRAM LOG THE ACCOUNT OUT? (added 2026-12-09)
            #
            # What happened that day: the account passed its login check at
            # 06:22, and at 06:25 the first search answered HTTP 404, the web
            # fallback answered 404 too, and the browser came back WITHOUT its
            # `sessionid` cookie -- Instagram had logged the account out. The
            # sweep filed it as a plain broken search (`http-404`), so the
            # account stayed "ready", the keyword was retried on the same dead
            # login, and nothing anywhere said "this account needs new
            # cookies". Every later run would have done the same.
            #
            # Now: a search that found nobody and did not cleanly finish asks
            # the browser whether it still holds the login cookie. If it does
            # not, the sweep says so in words `classify_failure` reads as
            # "expired" -- the runner takes the account out of rotation, the
            # keyword stays owed (never "searched, nobody there"), and the web
            # fallback is skipped: it answers a logged-out browser with a
            # handful of accounts, which would close the keyword as covered.
            logged_out = False
            if (not pushed_back and not by_name
                    and out.stopped not in ("exhausted", "cancelled")
                    and await self._logged_out()):
                logged_out = True
                mobile_stop = out.stopped
                out.stopped = "logged-out"
                out.complete = False
                out.error = (
                    "login_required: the Instagram account was logged out -- its "
                    "sessionid cookie is gone from the browser (the search answered "
                    f"{mobile_stop or 'nothing'}). Add fresh cookies for this account.")
                from backend.shared.logging import get_logger as _gl
                _gl("instagram").warning(
                    f"instagram: search for {keyword!r} failed ({mobile_stop}) and the "
                    f"account is no longer logged in -- keyword left owed, account "
                    f"handed back as expired")

            if logged_out:
                out.users = []
            elif pushed_back:
                # Keep what earlier pages already returned; ask nothing more
                # of this account. `complete` stays False and the stop code
                # makes the runner cool the session down and re-owe the
                # keyword (see _STOP_ASKING).
                out.users = list(by_name.values())
                out.complete = False
                from backend.shared.logging import get_logger as _gl
                _gl("instagram").warning(
                    f"instagram: search for {keyword!r} stopped -- {out.error}. No fallback "
                    f"request sent; the account is handed back to rest "
                    f"(governor: {governor_for('instagram').snapshot()})")
            elif not by_name and out.stopped == "exhausted":
                # The mobile API paged all the way to its own "no more
                # results" signal and genuinely found nobody -- a common,
                # valid outcome for a keyword with zero real Instagram
                # matches, NOT an extraction failure. Routing this through
                # run_strategies() would misreport it as "every strategy
                # failed" (an ERROR-level log for a normal empty search)
                # and pay for a pointless web-topsearch fallback call on
                # every such keyword. Only a mobile pass that did NOT
                # cleanly complete (http-403, cap:pages, an exception)
                # falls through to the web fallback below.
                out.users = []
                # ...EXCEPT right after the platform pushed back. An empty
                # answer from an account Instagram is throttling is exactly
                # what a throttle looks like, and filing it `exhausted`
                # (complete, satisfied, zero results) is the clean zero this
                # tool exists to refuse. Healthy platform: unchanged. Under
                # pushback: owed again, not silently "nothing there".
                if not governor_for("instagram").healthy():
                    out.stopped, out.complete = "empty-unconfirmed", False
            else:
                # Private mobile API first (richer), rendered search page
                # second. The DOM pass only runs when the API produced
                # nothing at all, a 403, or a payload whose shape we no
                # longer recognise, so a healthy sweep never pays for a
                # browser page.
                chain = await run_strategies(
                    f"instagram/search[{keyword!r}]",
                    [
                        ("api:mobile-topsearch", lambda: list(by_name.values())),
                        ("api:web-topsearch", lambda: web_search_users(
                            self.ctx, keyword, self.a.timeout, get=self._get, typed=typed)),
                    ],
                )
                out.users = chain.value or []
                if chain.degraded:
                    out.source = "web-api"
                    # the mobile leg failed, so whatever `stopped` recorded
                    # about it (http-403) no longer describes the sweep's
                    # outcome
                    out.stopped = "mobile-api-failed-web-recovered"
                    # The web leg is the shallow endpoint (a handful of
                    # accounts, no pagination): never "reached the end of
                    # the results", whatever the mobile leg had claimed.
                    out.complete = False
                    # ...and its error text describes the MOBILE leg, which
                    # is not the sweep's outcome -- so a throttle or a plain
                    # refusal is cleared, rather than have the runner
                    # quarantine an account whose search just worked.
                    #
                    # EXCEPT WHEN THE PLATFORM SAID THE SESSION ITSELF IS
                    # DEAD. A `login_required` or `challenge_required` is not
                    # a flaky endpoint: the web leg answers a logged-out
                    # browser too, with the 5 accounts the shallow endpoint
                    # gives instead of the ~37 the mobile one does, so every
                    # remaining keyword was "searched" through it, closed as
                    # covered, and the account never flagged. Kept, so the
                    # runner marks the session and replays the keyword on
                    # another account (what it was found to be doing, and
                    # why, is in the log line below).
                    if classify_failure(out.error) not in ("expired", "checkpointed"):
                        out.error = ""
                    # ...but the EVIDENCE is not erased: the governor already
                    # recorded what the mobile leg answered (note_response
                    # above), so repeated throttles still slow the platform
                    # down and can open its breaker. Say so in the log too --
                    # a fallback that fires on every sweep means the primary
                    # path is being refused, which someone should see.
                    from backend.shared.logging import get_logger as _gl
                    _gl("instagram").warning(
                        f"instagram: mobile search for {keyword!r} was refused; the "
                        f"web endpoint answered instead "
                        f"(governor: {governor_for('instagram').snapshot()})")

            out.hits = [
                user_to_row(u, keyword, source=out.source)
                for u in out.users
                if u.url
            ]
            if self.a.max_results:
                out.hits = out.hits[: self.a.max_results]
        except Exception as e:
            out.stopped, out.error = "error", f"{type(e).__name__}: {e}"
            out.where = diagnostics.where(e)
        finally:
            out.seconds = time.time() - started
            # In `finally` so a sweep that raised mid-parse still reports
            # which keys it matched before it did -- an exception during
            # extraction is one of the shapes a rename actually takes.
            out.schema = probe.report()
            if broken := probe.broken_keys():
                from backend.shared.logging import get_logger as _gl
                _gl("instagram").warning(
                    f"instagram: {keyword!r} -- attribute(s) no longer served where "
                    f"we look for them: {', '.join(broken)}. The search payload shape "
                    f"has changed; see user_from_node/iter_mobile_search_users")

        return out

