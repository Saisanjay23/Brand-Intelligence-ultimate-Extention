"""One person's habits per Chrome profile.

WHY. Every gap and every cursor path in page.py used to be drawn fresh from
the same ranges for every Chrome profile. Real people are not like that:
one types fast and evenly, another slowly with a stumble now and then; one
scrolls a wheel in notches, another swipes a trackpad. A site that records
input over weeks sees a person's habits stay put and differ from the next
person's. Fresh randomness on every action, identical across accounts, is a
pattern of its own.

So each Chrome profile gets a PERSONA: a fixed set of habits drawn once from
a seed made of the profile's name and this install's pairing token. The same
profile gets the same persona every run, on every restart; two profiles get
different ones; and two installs that both name a profile "Profile A" do not
share one. Each action still varies, but around that person's own centre.

What a persona shapes (see page.py and rhythm.py):
  * typing   -- median gap between keys, how uneven, the pause after a
                space, and a small rate of typos corrected with Backspace;
  * mouse    -- movement time by Fitts's law (far, small targets take
                longer), how often a move overshoots and corrects, how far
                from dead centre a click lands, how long the button is held;
  * scroll   -- a wheel (100 px notches in flicks) or a trackpad (bursts of
                small deltas that ease out), and how often the reader
                scrolls back up to look again;
  * reading  -- a multiplier on every pause between pages;
  * the day  -- personal offsets on the working hours, lunch, session and
                break lengths that rhythm.py applies.

EXTENSION_PERSONAS_ENABLED=false gives every profile the same middle-of-the-
range `baseline()` persona, for comparing behaviour with and without.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from functools import lru_cache

from backend.config.settings import settings


@dataclass(frozen=True)
class Persona:
    name: str
    seed: str
    # typing
    key_gap_s: float            # median gap between two keys
    key_sigma: float            # lognormal spread of that gap
    space_pause_s: float        # most extra pause after a space
    typo_rate: float            # chance per letter of hitting a neighbour key first
    # mouse
    fitts_a_s: float            # Fitts's law: fixed cost of a move
    fitts_b_s: float            # Fitts's law: seconds per bit of difficulty
    move_hz: float              # mousemove events per second while moving
    overshoot_rate: float       # chance a long move overshoots and corrects
    landing_px: float           # how far from the aimed point a click lands
    click_hold_s: tuple         # (min, max) button hold
    pre_click_s: tuple          # (min, max) settle between arriving and pressing
    # scroll
    scroll_device: str          # "wheel" or "trackpad"
    flick_notches: tuple        # (min, max) wheel notches per flick
    scroll_back_rate: float     # chance a scroll is followed by a look back up
    # reading and the day
    read_pace: float            # multiplier on pauses between pages
    day_start_shift_min: float  # personal offset on the configured start of day
    day_end_shift_min: float    # ... and end of day
    lunch_shift_min: float      # ... and lunch
    lunch_minutes: float
    session_scale: float        # multiplier on the median session length
    break_scale: float          # multiplier on the median break length

    def rng(self, *salt: object) -> random.Random:
        """A random source fixed by this persona and `salt` (a date, say),
        for choices that should repeat when asked again."""
        return random.Random(":".join([self.seed, *map(str, salt)]))


def _salt() -> str:
    """This install's pairing token, never stored or logged in the clear:
    it only goes into a hash. Blank if it cannot be read, which still gives
    every profile name its own persona."""
    try:
        from backend.extension.token import get_token
        return get_token()
    except Exception:                       # noqa: BLE001 - a seed, never fatal
        return ""


def _draw(name: str, seed: str) -> Persona:
    r = random.Random(seed)
    hold_lo = r.uniform(0.05, 0.08)
    settle_lo = r.uniform(0.03, 0.07)
    flick_lo = r.randint(2, 3)
    return Persona(
        name=name, seed=seed,
        key_gap_s=r.uniform(0.075, 0.17),
        key_sigma=r.uniform(0.22, 0.45),
        space_pause_s=r.uniform(0.04, 0.15),
        typo_rate=r.uniform(0.0, 0.025),
        fitts_a_s=r.uniform(0.08, 0.18),
        fitts_b_s=r.uniform(0.07, 0.14),
        move_hz=r.uniform(55, 110),
        overshoot_rate=r.uniform(0.08, 0.35),
        landing_px=r.uniform(1.5, 4.5),
        click_hold_s=(hold_lo, hold_lo + r.uniform(0.03, 0.08)),
        pre_click_s=(settle_lo, settle_lo + r.uniform(0.04, 0.1)),
        scroll_device="wheel" if r.random() < 0.65 else "trackpad",
        flick_notches=(flick_lo, flick_lo + r.randint(1, 3)),
        scroll_back_rate=r.uniform(0.03, 0.12),
        read_pace=r.uniform(0.8, 1.3),
        day_start_shift_min=r.uniform(-45, 45),
        day_end_shift_min=r.uniform(-60, 45),
        lunch_shift_min=r.uniform(-40, 40),
        lunch_minutes=r.uniform(25, 55),
        session_scale=r.uniform(0.7, 1.4),
        break_scale=r.uniform(0.7, 1.5),
    )


def baseline(name: str = "") -> Persona:
    """The middle of every range, for EXTENSION_PERSONAS_ENABLED=false."""
    return Persona(
        name=name, seed="baseline:" + name,
        key_gap_s=0.11, key_sigma=0.35, space_pause_s=0.1, typo_rate=0.0,
        fitts_a_s=0.12, fitts_b_s=0.1, move_hz=80, overshoot_rate=0.0,
        landing_px=3.0, click_hold_s=(0.055, 0.13), pre_click_s=(0.04, 0.14),
        scroll_device="wheel", flick_notches=(2, 5), scroll_back_rate=0.0,
        read_pace=1.0, day_start_shift_min=0, day_end_shift_min=0,
        lunch_shift_min=0, lunch_minutes=40, session_scale=1.0, break_scale=1.0,
    )


@lru_cache(maxsize=64)
def _cached(name: str, salt_digest: str) -> Persona:
    seed = hashlib.sha256(f"brand-intel-persona\0{salt_digest}\0{name}".encode()).hexdigest()
    return _draw(name, seed)


def for_chrome(name: str = "") -> Persona:
    """The persona of the Chrome profile called `name` ('' for a single
    unnamed Chrome)."""
    name = str(name or "")
    if not getattr(settings, "extension_personas_enabled", True):
        return baseline(name)
    return _cached(name, hashlib.sha256(_salt().encode()).hexdigest())


# Neighbouring keys on a US QWERTY keyboard: the typo a hand actually makes.
# Rows are staggered: each sits a fraction of a key to the right of the one
# above, so 'g' touches t, y above and v, b below -- not r or n.
_ROWS = ("qwertyuiop", "asdfghjkl", "zxcvbnm")
_STAGGER = (0.0, 0.25, 0.75)
NEIGHBOURS: dict[str, str] = {}
for _ri, _row in enumerate(_ROWS):
    for _ci, _ch in enumerate(_row):
        _x = _ci + _STAGGER[_ri]
        NEIGHBOURS[_ch] = "".join(
            other
            for _rj, _orow in enumerate(_ROWS) if abs(_rj - _ri) <= 1
            for _cj, other in enumerate(_orow)
            if other != _ch and abs(_cj + _STAGGER[_rj] - _x) <= (1.0 if _rj == _ri else 0.8))


def typo_for(ch: str, rng: random.Random) -> str:
    """A neighbouring key for letter `ch`, in the same case; '' if `ch` is
    not a letter on the keyboard map (digits, accents, punctuation)."""
    near = NEIGHBOURS.get(ch.lower(), "")
    if not near:
        return ""
    wrong = rng.choice(near)
    return wrong.upper() if ch.isupper() else wrong
