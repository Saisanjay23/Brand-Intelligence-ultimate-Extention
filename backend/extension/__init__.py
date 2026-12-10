"""Running scrapes inside the analyst's own Chrome, through the Brand-Intel
extension (chrome-extension/ at the repository root).

WHY. A browser this tool launches is a second device: copied cookies, its own
fingerprint, its own history. The extension runs the same engines in the
Chrome the account actually lives in, so the platform sees one login on one
device, and every request is made by the site's own page code.

HOW. The extension connects to this backend over a WebSocket
(api/extension.py). `bridge.py` owns that connection; `page.py` wraps it in
the small slice of Playwright's Page API the engines use (goto, response
events, evaluate, mouse, keyboard), so an engine such as
platforms/twitter/discovery_engine.py runs unchanged on top of it.
"""
