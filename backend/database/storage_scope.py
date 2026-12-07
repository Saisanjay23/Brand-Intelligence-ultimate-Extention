"""Which set of collections a piece of work reads and writes.

THE QUICK FEATURE IN ONE IDEA. Quick Discovery / Quick Analysis runs the
exact same discovery and analysis engines as a client sweep -- same
runner, same scoring, same triage, same exports -- but its results must
live somewhere else: in their own collections, for one day, with no client
behind them. Rather than fork the engines (and then keep two copies in
step for ever), the repositories that hold results ask this module for
the NAME of the collection to use. Normal work gets the name it always
had. Quick work gets the same name with a `quick_` prefix.

HOW THE ANSWER TRAVELS. A `ContextVar`. It is set for every request under
`/quick/...` (see `QuickScopeMiddleware` in backend/api/quick.py) and
explicitly around every quick job start. asyncio copies the current
context into every task it creates, so a sweep started inside the quick
scope keeps writing to the quick collections for its whole life -- its
workers, its avatar caching, its analysis saves -- long after the request
that started it has returned. A sweep started anywhere else never sees
the quick scope at all.

THE DEFAULT IS THE EMPTY STRING, and with it `name()` returns its input
unchanged. Nothing outside the quick feature sets this, so every existing
code path resolves to exactly the collection it used before this module
existed.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Iterator

# The one non-default namespace that exists. A constant rather than a free
# string so a typo cannot quietly create a third set of collections.
QUICK = "quick"

_namespace: ContextVar[str] = ContextVar("storage_namespace", default="")


def current() -> str:
    """The namespace in force here: "" (normal) or QUICK."""
    return _namespace.get()


def is_quick() -> bool:
    return _namespace.get() == QUICK


def name(base: str) -> str:
    """The collection to use for `base` in the current namespace.

    `name("profiles")` is "profiles" normally and "quick_profiles" inside
    the quick scope."""
    ns = _namespace.get()
    return f"{ns}_{base}" if ns else base


def quick_name(base: str) -> str:
    """The quick collection for `base`, whatever the current scope -- for
    the cleanup code, which runs outside any request."""
    return f"{QUICK}_{base}"


def enter(namespace: str) -> Token:
    """Switch namespace until `leave(token)`. For ASGI middleware, which
    cannot wrap the downstream call in a `with` block cleanly."""
    if namespace not in ("", QUICK):
        raise ValueError(f"unknown storage namespace {namespace!r}")
    return _namespace.set(namespace)


def leave(token: Token) -> None:
    _namespace.reset(token)


@contextmanager
def use(namespace: str) -> Iterator[None]:
    """`with use(QUICK): ...` -- everything inside, and every task created
    inside, reads and writes the quick collections."""
    token = enter(namespace)
    try:
        yield
    finally:
        leave(token)
