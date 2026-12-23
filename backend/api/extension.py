"""Where the Brand-Intel Chrome extension connects (see backend/extension/).

    WS  /extension/ws       one live connection per Chrome profile
    GET /extension/status   which Chromes are connected (never the token),
                            which client each one is working for, and
                            each client's home profile
    PUT /extension/homes/{client_id}   pin a client to a profile ("" = pick again)

WHO MAY CONNECT. The connection drives the analyst's logged-in Chrome, so
two checks, both required:
  1. the browser-set Origin header must be a chrome-extension:// origin --
     an ordinary web page the analyst visits cannot open this socket as the
     extension, because a page cannot forge its own Origin;
  2. the first message must carry the pairing token (backend/extension/
     token.py). It travels in the message, not the URL, so it never lands in
     an access log.
"""

from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from backend.extension.bridge import bridge, extension_platforms
from backend.extension.leases import chrome_leases
from backend.extension.token import token_matches
from backend.shared.logging import get_logger

log = get_logger("extension")

router = APIRouter(prefix="/extension", tags=["extension"])

_HELLO_TIMEOUT_S = 10


@router.get("/status")
async def extension_status() -> dict:
    """Whether the extension is connected, which platforms use it, and for
    each Chrome profile where it is in its day (working, on a break, at
    lunch, resting until ...) and the gist of its persona."""
    from backend.extension import rhythm
    out = {**bridge.status(), "platforms": sorted(extension_platforms())}
    out["chromes"] = [{**c, "day": rhythm.status(c.get("name") or "")}
                      for c in out.get("chromes") or []]
    out.update(chrome_leases.status())
    return out


class HomeBody(BaseModel):
    chrome: str = Field("", max_length=40)


@router.put("/homes/{client_id}")
async def set_home(client_id: str, body: HomeBody) -> dict:
    """Pin this client to one Chrome profile (its name as the extension's
    Settings give it), or send an empty name to let the next sweep pick the
    least-busy profile again."""
    chrome_leases.set_home(client_id, body.chrome.strip())
    return {"client_id": client_id, "chrome": chrome_leases.homes().get(client_id, "")}


@router.websocket("/ws")
async def extension_socket(ws: WebSocket) -> None:
    origin = ws.headers.get("origin", "")
    if not origin.startswith("chrome-extension://"):
        log.warning(f"refused an extension connection from origin {origin or '(none)'}")
        await ws.close(code=4403)
        return
    await ws.accept()
    try:
        raw = await asyncio.wait_for(ws.receive_text(), timeout=_HELLO_TIMEOUT_S)
        hello = json.loads(raw)
    except Exception:
        await ws.close(code=4400)
        return
    if not isinstance(hello, dict) or hello.get("type") != "hello" \
            or not token_matches(str(hello.get("token") or "")):
        log.warning("refused an extension connection: wrong or missing pairing token")
        await ws.send_text(json.dumps({"type": "refused", "reason": "wrong pairing token"}))
        await ws.close(code=4401)
        return

    send_lock = asyncio.Lock()

    async def send(text: str) -> None:
        async with send_lock:
            await ws.send_text(text)

    async def close() -> None:
        await ws.close(code=4409)

    info = {"version": str(hello.get("version") or ""), "userAgent": str(hello.get("userAgent") or ""),
            "name": str(hello.get("name") or "")}
    attached = await bridge.attach(send, close, info)
    # The hub answers (that Chrome, its connection number); a lone Bridge
    # (tests) answers just the number.
    chrome, conn = attached if isinstance(attached, tuple) else (bridge, attached)
    await send(json.dumps({"type": "welcome", "name": chrome.name,
                           "platforms": sorted(extension_platforms())}))
    why = "extension disconnected"
    try:
        while True:
            chrome.feed(await ws.receive_text())
    except WebSocketDisconnect as e:
        why = f"extension disconnected (code {e.code})"
    except Exception as e:
        why = f"extension connection failed: {type(e).__name__}: {e}"
    finally:
        chrome.detach(conn, why)
