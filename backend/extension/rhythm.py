"""A working day for each Chrome profile: hours, sessions, breaks, lunch.

WHY. Platforms judge an account by its behaviour over hours and days, not
by one page view. A person searches in sessions of a quarter to half an
hour, steps away, comes back, has lunch, and stops in the evening. An
account that searches without a gap from 09:00 to 02:00 is not a person,
however human each click looks. Personas (persona.py) shape each action;
this shapes the day.

THE RULES, per Chrome profile (one profile = one person):
  * WORKING HOURS. `extension_active_hours` (default 09:00-21:00, local
    time), shifted by the persona's own offsets plus up to 10 minutes that
    change from day to day. Outside them `hold` raises `ChromeResting`, a
    kind of `account_budget.DailyLimitReached`: the runners already treat
    that as "this account is done for now, the rest is owed, with this
    reason" (and hand the queue to another Chrome that is still working).
    Waiting out a night inside a job would be a hung job, not pacing.
  * SESSIONS AND BREAKS. A session lasts around `extension_session_minutes`
    (the persona's scale, then lognormal), and is followed by a break of
    around `extension_break_minutes`. A break is WAITED, like an hourly
    ceiling: a Stop ends the wait at once. Every worker on that Chrome
    waits for the same break -- a person does not keep searching X in one
    tab while on a break from Facebook in the other.
  * IDLE COUNTS AS REST. A Chrome that did nothing for longer than a break
    starts a fresh session when work comes in.
  * LUNCH. `extension_lunch_time` (default 13:00) shifted by the persona,
    25-55 minutes. Waited like a break.
  * REST DAYS. `extension_rest_days` ("sat,sun"; default none).

State is kept in memory: a restart starts a fresh session, which is a few
minutes of difference, never a day's.

EXTENSION_SESSIONS_ENABLED=false turns all of it off.
"""

from __future__ import annotations

import asyncio
import math
import random
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable, Optional

from backend.config.settings import settings
from backend.extension.persona import Persona, for_chrome
from backend.shared import account_budget

# Swappable in tests.
_clock: Callable[[], float] = time.time
_sleep = asyncio.sleep

_TICK_S = 0.5
_DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class ChromeResting(account_budget.DailyLimitReached):
    """This Chrome profile is outside its working hours (or on a rest day):
    no more work now, the rest is owed. `resets_at` is when it starts again."""

    def __init__(self, chrome: str, resets_at: float, why: str) -> None:
        Exception.__init__(self, _resting_message(chrome, resets_at, why))
        self.platform_id = ""
        self.kind = "session"
        self.used = 0
        self.limit = 0
        self.resets_at = resets_at
        self.why = why


def _who(chrome: str) -> str:
    return f"your Chrome {chrome!r}" if chrome else "your Chrome"


def _resting_message(chrome: str, resets_at: float, why: str) -> str:
    when = datetime.fromtimestamp(resets_at)
    day = "" if when.date() == datetime.fromtimestamp(_clock()).date() else when.strftime("%a ")
    return (f"{_who(chrome)} is resting -- {why}; it starts again at "
            f"{day}{when.strftime('%H:%M')} (EXTENSION_ACTIVE_HOURS). Anything not "
            f"reached is left owed for the next run")


# ------------------------------------------------------------------ the day

def _hhmm(text: str) -> Optional[int]:
    """'09:30' -> 570 minutes; None when blank or unreadable."""
    try:
        h, m = str(text).strip().split(":")
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return None


def _hours() -> Optional[tuple[int, int]]:
    raw = str(getattr(settings, "extension_active_hours", "") or "").strip()
    if "-" not in raw:
        return None
    a, b = raw.split("-", 1)
    start, end = _hhmm(a), _hhmm(b)
    if start is None or end is None or start == end:
        return None
    return start, end


def _rest_days() -> set[int]:
    raw = str(getattr(settings, "extension_rest_days", "") or "").lower()
    return {_DAY_NAMES.index(d.strip()[:3]) for d in raw.split(",") if d.strip()[:3] in _DAY_NAMES}


def _midnight(d: date) -> datetime:
    return datetime(d.year, d.month, d.day)


def window(p: Persona, d: date) -> Optional[tuple[datetime, datetime]]:
    """This persona's working hours on day `d`, or None on a rest day.
    May run past midnight (e.g. 20:00-02:00)."""
    hours = _hours()
    if d.weekday() in _rest_days():
        return None
    if hours is None:
        return _midnight(d), _midnight(d) + timedelta(days=1)
    start, end = hours
    if end <= start:
        end += 24 * 60
    daily = p.rng("hours", d.isoformat())
    s = start + p.day_start_shift_min + daily.uniform(-10, 10)
    e = end + p.day_end_shift_min + daily.uniform(-10, 10)
    e = max(e, s + 60)                      # never a working day under an hour
    return _midnight(d) + timedelta(minutes=s), _midnight(d) + timedelta(minutes=e)


def lunch(p: Persona, d: date) -> Optional[tuple[datetime, datetime]]:
    at = _hhmm(str(getattr(settings, "extension_lunch_time", "") or ""))
    if at is None or d.weekday() in _rest_days():
        return None
    daily = p.rng("lunch", d.isoformat())
    s = at + p.lunch_shift_min + daily.uniform(-10, 10)
    length = p.lunch_minutes * daily.uniform(0.85, 1.15)
    return _midnight(d) + timedelta(minutes=s), _midnight(d) + timedelta(minutes=s + length)


def working_now(p: Persona, now: datetime) -> bool:
    for d in (now.date() - timedelta(days=1), now.date()):
        w = window(p, d)
        if w and w[0] <= now < w[1]:
            return True
    return False


def next_start(p: Persona, now: datetime) -> datetime:
    """When this persona's next working window opens after `now`."""
    for k in range(0, 9):
        w = window(p, now.date() + timedelta(days=k))
        if w and w[0] > now:
            return w[0]
    return now + timedelta(days=1)          # every day a rest day: a mistake; try tomorrow


def _resting_why(p: Persona, now: datetime) -> str:
    if now.date().weekday() in _rest_days():
        return f"{now.strftime('%A')} is a rest day (EXTENSION_REST_DAYS)"
    return "outside its working hours"


# --------------------------------------------------------- sessions, breaks

def _session_seconds(p: Persona) -> float:
    median = max(1.0, float(getattr(settings, "extension_session_minutes", 25) or 25)) * 60
    return min(median * 2.8, max(median * 0.25,
               random.lognormvariate(math.log(median * p.session_scale), 0.35)))


def _median_break(p: Persona) -> float:
    return max(0.5, float(getattr(settings, "extension_break_minutes", 5) or 5)) * 60 * p.break_scale


def _break_seconds(p: Persona) -> float:
    median = _median_break(p)
    return min(median * 5, max(median * 0.3, random.lognormvariate(math.log(median), 0.5)))


@dataclass
class _State:
    session_ends: float = 0.0     # 0 = no session running
    break_until: float = 0.0
    break_kind: str = ""
    last_action: float = 0.0


_states: dict[str, _State] = {}


def reset() -> None:
    """Forget every Chrome's session (tests)."""
    _states.clear()


def status(chrome: str = "") -> dict:
    """What a Chrome profile is doing right now, for /extension/status."""
    p = for_chrome(chrome)
    now = _clock()
    st = _states.get(chrome) or _State()
    dt = datetime.fromtimestamp(now)
    if not getattr(settings, "extension_sessions_enabled", True):
        return {"state": "always", "persona": persona_summary(p)}
    if not working_now(p, dt):
        return {"state": "resting", "until": next_start(p, dt).timestamp(),
                "persona": persona_summary(p)}
    if st.break_until > now:
        return {"state": st.break_kind or "break", "until": st.break_until,
                "persona": persona_summary(p)}
    return {"state": "working" if st.session_ends > now else "ready",
            "session_ends": st.session_ends or None, "persona": persona_summary(p)}


def persona_summary(p: Persona) -> dict:
    """The habits worth showing an analyst, rounded. No seed."""
    return {
        "typing_ms": round(p.key_gap_s * 1000),
        "typo_pct": round(p.typo_rate * 100, 1),
        "scroll": p.scroll_device,
        "reading_pace": round(p.read_pace, 2),
    }


async def _wait(until: float, should_stop: Callable[[], bool]) -> bool:
    """Wait until `until` (epoch seconds) -> False if stopped first."""
    while True:
        if should_stop():
            return False
        left = until - _clock()
        if left <= 0:
            return True
        await _sleep(min(_TICK_S, left))


async def hold(chrome: str, should_stop: Callable[[], bool], *, log=None, label: str = "",
               on_wait: Optional[Callable[[str], None]] = None) -> bool:
    """The call a runner makes before each search or profile visit in a
    Chrome profile. Returns at once inside a working session; WAITS through
    a break or lunch that is due; raises `ChromeResting` outside working
    hours. -> False only when stopped while waiting."""
    if should_stop():
        return False
    if not getattr(settings, "extension_sessions_enabled", True):
        return True
    chrome = str(chrome or "")
    p = for_chrome(chrome)
    st = _states.setdefault(chrome, _State())

    while True:
        now = _clock()
        dt = datetime.fromtimestamp(now)
        if not working_now(p, dt):
            st.session_ends = 0.0
            st.break_until = 0.0
            raise ChromeResting(chrome, next_start(p, dt).timestamp(), _resting_why(p, dt))

        if st.break_until <= now:
            # Idle for longer than a break is a rest already taken.
            if st.last_action and now - st.last_action > _median_break(p):
                st.session_ends = 0.0
            ln = lunch(p, dt.date())
            if ln and ln[0] <= dt < ln[1]:
                st.break_until, st.break_kind = ln[1].timestamp(), "lunch"
                st.session_ends = 0.0
            elif not st.session_ends:
                st.session_ends = now + _session_seconds(p)
            elif now >= st.session_ends:
                length = _break_seconds(p)
                st.break_until, st.break_kind = now + length, "break"
                st.session_ends = 0.0

        if st.break_until > now:
            end_of_day = None
            for d in (dt.date() - timedelta(days=1), dt.date()):
                w = window(p, d)
                if w and w[0] <= dt < w[1]:
                    end_of_day = w[1].timestamp()
            if end_of_day is not None and st.break_until >= end_of_day:
                # The break runs past the end of the day: that is the day over.
                st.break_until = 0.0
                raise ChromeResting(chrome, next_start(p, dt).timestamp(),
                                    "its working day ended")
            minutes = max(1, round((st.break_until - now) / 60))
            what = "lunch" if st.break_kind == "lunch" else "a break"
            msg = (f"{_who(chrome)} is on {what} -- back in about {minutes} min "
                   f"(at {datetime.fromtimestamp(st.break_until).strftime('%H:%M')})")
            if log:
                log.info(f"{label}: {msg}" if label else msg)
            if on_wait:
                try:
                    on_wait(msg)
                except Exception:                # noqa: BLE001 - a progress note, never fatal
                    pass
            if not await _wait(st.break_until, should_stop):
                return False
            continue                             # re-check: the day may have ended meanwhile

        st.last_action = now
        return True
