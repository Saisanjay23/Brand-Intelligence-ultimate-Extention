"""Offline checks for shared CDN pauses, including responses from either transport."""

from email.utils import formatdate
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.api import media
from backend.services import avatar_cache
from backend.shared import imagefetch


HOST = "cdn.cdninstagram.com"
FIRST = f"https://{HOST}/first.jpg"
SECOND = f"https://{HOST}/second.jpg"
OTHER = "https://pbs.twimg.com/third.jpg"


@pytest.mark.parametrize("header,expected", [
    ("120", 120), (formatdate(160, usegmt=True), 60), ("0", 0),
    (formatdate(90, usegmt=True), 0), ("not a date", 60), ("", 60),
])
def test_retry_after_uses_monotonic_time_and_the_longest_active_pause(monkeypatch, header, expected):
    clock = SimpleNamespace(time=lambda: 100, monotonic=lambda: 7)
    monkeypatch.setattr(imagefetch, "time", clock)
    assert imagefetch.defer_image_host(HOST, header) == expected
    clock.time = lambda: 9999  # Advancing wall time cannot expire an active pause.
    if expected:
        assert imagefetch.defer_image_host(HOST, "1") == expected
        with pytest.raises(imagefetch.ImageFetchError) as error:
            imagefetch.check_image_host(HOST.upper())
        assert error.value.retry_after_s == expected
        assert not error.value.gone
    clock.monotonic = lambda: 7 + expected
    imagefetch.check_image_host(HOST)


@pytest.mark.asyncio
@pytest.mark.parametrize("fast", [False, True])
@pytest.mark.parametrize("status", [429, 503])
async def test_real_response_headers_pause_only_the_affected_host(monkeypatch, fast, status):
    monkeypatch.setattr(imagefetch.fast_http, "available", lambda: fast)
    if fast:
        response = SimpleNamespace(status_code=status, headers={"Retry-After": "90"}, url=FIRST)
        context = MagicMock()
        context.__aenter__.return_value = response
        request = MagicMock(return_value=context)
        monkeypatch.setattr(imagefetch.fast_http, "_session", lambda: SimpleNamespace(stream=request))
    else:
        response = SimpleNamespace(status=status, headers={"Retry-After": "90"})
        context = MagicMock()
        context.__aenter__.return_value = response
        request = MagicMock(return_value=context)
        monkeypatch.setattr(imagefetch, "client", AsyncMock(return_value=SimpleNamespace(get=request)))

    with pytest.raises(imagefetch.ImageFetchError) as first:
        await imagefetch.fetch_image(FIRST)
    assert first.value.upstream == status
    assert first.value.retry_after_s == pytest.approx(90)

    gone, deferred = set(), set()
    assert await avatar_cache.cache_one(SECOND, gone=gone, deferred=deferred) == (None,) * 4
    assert deferred == {SECOND}
    assert not gone
    response = await media.avatar(SECOND)
    assert response.status_code == 429
    assert int(response.headers["Retry-After"]) in (89, 90)
    assert request.call_count == 1

    with pytest.raises(imagefetch.ImageFetchError):
        await imagefetch.fetch_image(OTHER)
    assert request.call_count == 2


@pytest.mark.asyncio
async def test_redirect_and_transport_fallback_respect_existing_pause(monkeypatch):
    imagefetch.defer_image_host(HOST, "100")
    fallback = AsyncMock()
    monkeypatch.setattr(imagefetch, "_hop_aiohttp", fallback)
    monkeypatch.setattr(imagefetch.fast_http, "available", lambda: True)
    redirect = AsyncMock(return_value=imagefetch._Hop(302, FIRST, "", b""))
    monkeypatch.setattr(imagefetch, "_hop_fast", redirect)
    with pytest.raises(imagefetch.ImageFetchError):
        await imagefetch.fetch_image(OTHER)
    redirect.assert_awaited_once_with(OTHER)

    async def failed_transport(url):
        imagefetch.defer_image_host("pbs.twimg.com", "10")
        raise imagefetch.fast_http.FastHttpTransportError("timeout")

    monkeypatch.setattr(imagefetch, "_hop_fast", failed_transport)
    with pytest.raises(imagefetch.ImageFetchError):
        await imagefetch.fetch_image(OTHER)
    fallback.assert_not_awaited()
