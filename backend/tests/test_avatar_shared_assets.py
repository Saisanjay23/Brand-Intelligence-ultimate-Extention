"""Offline coverage for one image shared by multiple discovery rows."""

import asyncio
from unittest.mock import AsyncMock, Mock, call, patch

import pytest

from backend.services import avatar_cache as cache
from backend.shared.imagefetch import FetchedImage
from backend.shared.imagehashing import ImageFingerprint


def row(profile, image):
    return {"url": f"https://example.invalid/{profile}", "entity_id": profile,
            "profile_image_url": image}


@pytest.mark.asyncio
@pytest.mark.parametrize("inline", [False, True])
async def test_image_processing_can_finish_while_storage_is_waiting(monkeypatch, inline):
    processed = asyncio.Event()
    loop = asyncio.get_running_loop()
    fp = ImageFingerprint("aa", "bb", 1, 1)

    def fingerprint(data):
        assert data == b"abc"
        loop.call_soon_threadsafe(processed.set)
        return fp

    async def store(data, mime):
        assert (data, mime) == (b"abc", "image/png")
        await asyncio.wait_for(processed.wait(), 2)
        return "sha"

    fetch = AsyncMock(return_value=FetchedImage(b"abc", "image/png"))
    monkeypatch.setattr(cache, "allowed", lambda url: True)
    monkeypatch.setattr(cache, "fetch_image", fetch)
    monkeypatch.setattr(cache, "fingerprint", fingerprint)
    monkeypatch.setattr(cache, "embed", lambda data: [0.25])
    monkeypatch.setattr(cache, "default_avatar_match", lambda *args: "")
    monkeypatch.setattr(cache, "is_generated_avatar", lambda *args: True)
    monkeypatch.setattr(cache.avatars_db, "store", store)
    url = "data:image/png;base64,YWJj" if inline else "https://example.invalid/picture.png"
    result = await cache.cache_one(url, retries=0, platform="facebook", want_embedding=True)
    assert result == ("sha", fp.to_dict(), [0.25], None if inline else "generated-avatar")
    assert fetch.await_count == (0 if inline else 1)


@pytest.mark.asyncio
async def test_image_bytes_survive_unavailable_fingerprints_and_embeddings(monkeypatch):
    monkeypatch.setattr(cache.avatars_db, "store", AsyncMock(return_value="sha"))
    monkeypatch.setattr(cache, "fingerprint", Mock(side_effect=ValueError("bad image")))
    monkeypatch.setattr(cache, "embed", Mock(side_effect=ValueError("cannot embed")))
    assert await cache.cache_one("data:image/png;base64,YWJj", want_embedding=True) == (
        "sha", None, None, None)
    monkeypatch.setattr(cache.avatars_db, "store", AsyncMock(side_effect=RuntimeError("storage offline")))
    assert await cache.cache_one("data:image/png;base64,YWJj") == (None, None, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(("fp", "embedding", "expected_fields"), [
    ({"phash": "aa", "dhash": "bb"}, [0.5],
     {"avatar_phash": "aa", "avatar_dhash": "bb", "avatar_embedding": [0.5]}),
    ({"phash": "aa", "dhash": "bb"}, None, {"avatar_phash": "aa", "avatar_dhash": "bb"}),
    ({"phash": "aa", "dhash": ""}, [0.5], {}),
    (None, None, {}),
])
async def test_image_evidence_uses_one_narrow_profile_update(monkeypatch, fp, embedding, expected_fields):
    target = row("a", "https://cdn.example.invalid/a")
    collection = AsyncMock()
    collection.update_one.return_value.matched_count = 1
    monkeypatch.setattr(cache.profiles_db, "db", lambda: {cache.profiles_db.PROFILES: collection})
    monkeypatch.setattr(cache.profiles_db, "existing_avatar_urls", AsyncMock(return_value={}))
    monkeypatch.setattr(cache.logos_db, "has_any", AsyncMock(return_value=False))
    monkeypatch.setattr(cache, "cache_one", AsyncMock(return_value=("sha", fp, embedding, None)))
    score = AsyncMock(return_value=0)
    monkeypatch.setattr(cache.logo_match, "match_profiles", score)

    assert await cache.cache_for_profiles("client", "instagram", [target]) == 1
    collection.update_one.assert_awaited_once_with(
        {"client_id": "client", "platform": "instagram",
         "$or": [{"entity_id": "a"}, {"url": target["url"]}, {"urls": target["url"]}]},
        {"$set": {"avatar_sha": "sha", **expected_fields}},
    )
    score.assert_awaited_once_with("client", "instagram", [
        {**target, "avatar_sha": "sha", "avatar_fingerprint": fp, "avatar_embedding": embedding},
    ])


@pytest.mark.asyncio
async def test_shared_image_fans_out_evidence_and_scores_to_each_profile(monkeypatch):
    image = "https://cdn.example.invalid/picture?signature=one"
    other = "https://cdn.example.invalid/picture?signature=two"
    rows = [row("a", image), row("b", image), row("c", other), row("warm", other)]
    fp = {"phash": "aa", "dhash": "bb"}
    vec = [0.5]

    async def capture(url, **kwargs):
        return ("sha1" if url == image else "sha2", fp, vec, "default-avatar-hash")

    fetch = AsyncMock(side_effect=capture)
    save = AsyncMock(return_value=True)
    fingerprint = AsyncMock()
    verdict = AsyncMock()
    score = AsyncMock(return_value=0)
    monkeypatch.setattr(cache, "cache_one", fetch)
    monkeypatch.setattr(cache.logos_db, "has_any", AsyncMock(return_value=True))
    monkeypatch.setattr(cache, "embedding_available", lambda: True)
    monkeypatch.setattr(cache.profiles_db, "existing_avatar_urls",
                        AsyncMock(return_value={rows[-1]["url"]: other}))
    monkeypatch.setattr(cache.profiles_db, "set_avatar_sha", save)
    monkeypatch.setattr(cache.profiles_db, "set_avatar_fingerprint", fingerprint)
    monkeypatch.setattr(cache.profiles_db, "set_has_logo", verdict)
    monkeypatch.setattr(cache.logo_match, "match_profiles", score)

    assert await cache.cache_for_profiles("client", "instagram", iter(rows)) == 3
    assert sorted(c.args[0] for c in fetch.await_args_list) == sorted((image, other))
    assert all(c.kwargs["want_embedding"] for c in fetch.await_args_list)
    assert fingerprint.await_count == verdict.await_count == save.await_count == 3
    for target, sha in zip(rows, ("sha1", "sha1", "sha2")):
        who = {"url": target["url"], "entity_id": target["entity_id"]}
        assert call("client", "instagram", sha, **who) in save.await_args_list
        assert call("client", "instagram", "aa", "bb", embedding=vec,
                    **who) in fingerprint.await_args_list
        assert call("client", "instagram", False, strength=cache.logo_verdict.PIXELS,
                    source="default-avatar-hash", **who) in verdict.await_args_list
    scored = score.await_args.args[2]
    assert scored == [dict(target, avatar_sha=sha, avatar_fingerprint=fp, avatar_embedding=vec)
                      for target, sha in zip(rows, ("sha1", "sha1", "sha2"))]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["gone", "deferred"])
async def test_shared_refusal_does_not_retry_and_marks_only_gone_assets(kind):
    image = "https://cdn.example.invalid/old.png"
    rows = [row("a", image), row("b", image)]

    async def refused(url, **kwargs):
        kwargs[kind].add(url)
        return None, None, None, None

    fetch = AsyncMock(side_effect=refused)
    gone = AsyncMock()
    with patch.object(cache, "cache_one", fetch), \
         patch.object(cache.profiles_db, "existing_avatar_urls", AsyncMock(return_value={})), \
         patch.object(cache.logos_db, "has_any", AsyncMock(return_value=False)), \
         patch.object(cache.profiles_db, "note_avatar_gone", gone):
        assert await cache.cache_for_profiles("client", "youtube", rows) == 0
    fetch.assert_awaited_once()
    if kind == "gone":
        assert gone.await_count == len(rows)
        for target in rows:
            assert call("client", "youtube", image, url=target["url"],
                        entity_id=target["entity_id"]) in gone.await_args_list
    else:
        gone.assert_not_awaited()
