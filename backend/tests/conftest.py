"""Test-suite isolation.

KEEP THE TEST SUITE OUT OF THE AUDIT TRAIL.

`shared/logging.py` attaches a JSONL file handler that appends every record
to `settings.log_path / brand_intel.jsonl`, and its own docstring says why
that file exists: "A scrape must stay auditable weeks later when a report
drives a takedown and someone asks where a field came from." The handler
resolves `settings.log_path` inside `emit()`, on every write, so a test run
appends to the SAME file the running server is writing -- and pytest sets up
no isolation of its own.

What that actually cost, twice, in one afternoon:

  * `facebook/search['Gautam Adani'/people]: every strategy failed` was read
    as a six-day-old coverage bug and reported as one. Some of those lines
    were real; others were fixtures. Separating them took a keyword-by-tab
    breakdown, and the giveaway was a fixture keyword nobody would ever
    search for real ('Zzyxwq Adanixyz Fakebrand').

  * `could not persist refreshed cookies: Browser context disconnected`,
    115 occurrences, was reported to the operator as a ~20% production
    failure rate on the last cookie write. Every single one turned out to
    be this suite: the surrounding lines name `fb_bot_1`, `twitter/c1` and
    `x.com/target`, which are fixtures, not accounts.

Both diagnoses were wrong in the same direction -- test data read as
production incidents -- and an audit trail that cannot be trusted to
describe only real scraping is not an audit trail. Redirecting the path is
enough: `emit()` re-reads it per record, so nothing needs to know it moved.
"""

from __future__ import annotations

import pytest

from backend.config.settings import settings


@pytest.fixture(autouse=True, scope="session")
def _isolate_audit_log(tmp_path_factory):
    """Point the JSONL audit trail at a throwaway directory for the run.

    Session-scoped and autouse: no test should have to remember this, and
    the very first record written (module import time, before any test
    body runs) must already land somewhere harmless.
    """
    original = settings.log_path
    settings.log_path = tmp_path_factory.mktemp("audit-log")
    try:
        yield
    finally:
        settings.log_path = original


@pytest.fixture(autouse=True)
def _extension_mode_off(monkeypatch):
    """Every test starts with NO platform routed through the Chrome
    extension, whatever this machine's .env says (the extension copy sets
    BROWSER_EXTENSION_PLATFORMS=twitter). Tests about the extension turn
    it on themselves."""
    monkeypatch.setattr(settings, "browser_extension_platforms", "")


@pytest.fixture(autouse=True)
def _fresh_chrome_leases(tmp_path):
    """Every test starts with no Chrome profile leased and no client homes,
    kept in a temporary file -- never this machine's session/chrome_homes.json."""
    from backend.extension.leases import chrome_leases
    chrome_leases.__init__(homes_path=tmp_path / "chrome_homes.json")
    yield
    chrome_leases.__init__(homes_path=tmp_path / "chrome_homes.json")


@pytest.fixture(autouse=True)
def _no_known_profiles(monkeypatch):
    """A discovery worker reads the client's stored profiles before it
    sweeps (profile_repository.known_identifiers, for the no-miss cap). No
    test may reach a real MongoDB for that: by default the client has none.
    test_incremental_discovery.py sets its own."""
    from backend.database.repositories import profile_repository

    async def _none(client_id, platform):
        return frozenset(), frozenset()

    monkeypatch.setattr(profile_repository, "known_identifiers", _none)


@pytest.fixture(autouse=True)
def _chrome_sessions_off(monkeypatch):
    """Working hours, breaks and lunch (extension/rhythm.py) depend on the
    clock, so a test run at 23:00 would find every Chrome resting. Off for
    every test; test_chrome_extension_rhythm.py turns them on with a fake
    clock."""
    from backend.extension import rhythm
    monkeypatch.setattr(settings, "extension_sessions_enabled", False)
    rhythm.reset()


@pytest.fixture(autouse=True)
def _fresh_pushback_governors(monkeypatch):
    """Every test starts with healthy pacing governors.

    They are process-wide, so a test that feeds a platform a 429 left it
    "unhealthy" for every test that ran after it -- the Instagram stealth
    test failed or passed depending on file order.
    """
    from backend.shared import imagefetch, pushback

    monkeypatch.setattr(imagefetch, "_host_deadlines", {})
    pushback.reset_all()
    yield
    pushback.reset_all()


@pytest.fixture(autouse=True)
def _fresh_account_budgets():
    """Every test starts with an empty hourly count per account.

    Process-wide like the governors above, and worse if leaked: the suite
    runs far more fake Instagram searches than one hour's ceiling, so a
    count carried between tests would make a late test WAIT for an hour.
    Session claims are cleared for the same reason -- a linked-account
    claim left behind would hold a later test's Threads session back."""
    from backend.sessions import manager
    from backend.shared import account_budget

    account_budget.budget().reset()
    manager._claim_accounts.clear()
    yield
    account_budget.budget().reset()
    manager._claim_accounts.clear()


@pytest.fixture(autouse=True)
def _no_real_egress_lookup(monkeypatch):
    """The network-change guard (shared/egress.py) asks a public IP service
    where this machine is. Off for every test, so none of them reaches the
    network or is held by the machine they happen to run on; the tests that
    are ABOUT the guard switch it on and feed it a fake lookup."""
    from backend.config.settings import settings
    from backend.shared import egress

    monkeypatch.setattr(settings, "meta_egress_guard", False)
    egress.reset()
    yield
    egress.reset()


# Every SMTP send the suite attempted, for tests that want to assert on it.
SENT_EMAILS: list[dict] = []


@pytest.fixture(autouse=True, scope="session")
def _no_real_email():
    """NO TEST MAY EVER SEND A REAL EMAIL.

    Jobs and Scheduler runs now mail failure reports on their own
    (services/failure_alerts.py), and the SMTP settings live in MongoDB --
    so a test run on a machine whose database is up would mail the
    operator a report about fixture keywords. Patched at the lowest level,
    the SMTP connection itself, so everything above it (settings,
    rendering, STARTTLS handling, the retry) still runs exactly as it does
    for real -- and a test that patches smtplib itself still wins.
    """
    from backend.services import email_service

    class _NoNetworkSMTP:
        def __init__(self, host="", port=0, *a, **kw):
            self.host = host

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def ehlo(self, *a, **kw):
            return (250, b"ok")

        def has_extn(self, name):
            return False

        def starttls(self, *a, **kw):
            return (220, b"ok")

        def login(self, *a, **kw):
            return (235, b"ok")

        def sendmail(self, sender, recipients, text):
            SENT_EMAILS.append({"to": list(recipients), "text": text})
            return {}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(email_service.smtplib, "SMTP", _NoNetworkSMTP)
        mp.setattr(email_service.smtplib, "SMTP_SSL", _NoNetworkSMTP)
        yield


@pytest.fixture(autouse=True)
def _no_extension_reconnect_wait(monkeypatch):
    """A run waits a few seconds for a briefly-disconnected Chrome extension
    (extension/bridge.py::wait_connected). Tests decide connected or not up
    front, so the wait is switched off; the grace itself has its own test."""
    from backend.extension import bridge as _bridge
    monkeypatch.setattr(_bridge, "RECONNECT_GRACE_S", 0.0)
