# Brand-Intel Browser Link (Chrome extension)

Open the toolbar icon to read and navigate the current page in Chrome's side panel.
The panel works independently of the dashboard. Pairing the extension also lets
the dashboard run **X (Twitter), Facebook, Instagram, Threads and TikTok discovery
and analysis** in dedicated tabs using this Chrome profile's logins.

## Try the page assistant

1. Open `chrome://extensions`, enable **Developer mode** and choose **Load unpacked**.
   Select this `chrome-extension` directory. For an existing installation, click **Reload**.
2. Open a webpage and click the **Brand-Intel Browser Link** toolbar icon. The panel
   shows the target page title and site. On a new site, click the toolbar icon
   again if Chrome asks for page access. Internal Chrome pages are restricted.
3. Click **Outline** or enter a command. Try `find annual report` or `scroll down`
   on a long document. Scroll steps overlap so you can keep your place. Chrome's
   reduced-motion setting is respected.

| Command | Result |
|---|---|
| `outline` or `headings` | Shows up to 30 headings in document order and their levels. |
| `links` | Lists up to 30 named links. |
| `read` | Shows the page excerpts directly, including when the on-device model is unavailable. |
| `find <text>` | Selects the first matching text and brings it into view. |
| `scroll up`, `scroll down` | Moves one reading step in the pane at the center of the page. |
| `summarize`, `ask <question>`, or a plain-language request such as “Explain the deadline” | Uses Chrome's on-device model to answer from a bounded page excerpt. Expand **Page excerpts** to check its answer. |
| `help` | Shows the command list. |

Page Q&A is an optional English-language feature. It requires a compatible
desktop Chrome installation and device. If Chrome offers a model download,
the panel shows **Set up on-device AI**. Start it explicitly and retry your
question when setup finishes. **Stop** cancels the current request. Page
commands such as Outline work without a model or a backend.
[Chrome Prompt API and device requirements](https://developer.chrome.com/docs/ai/prompt-api)

The panel reads the main document's rendered text and skips form fields and
editable content. Each answer uses up to 60 passages totaling 5,500 characters.
Embedded frames, shadow DOM and text drawn into a canvas are outside this
reader's scope. Each question uses the current excerpt independently. The
panel clears its transcript when you switch pages. It displays model output
as text. Model answers cannot invoke browser actions.

When a visible password field, one-time-code input or labeled verification
frame has focus, the panel asks you to finish that step in the tab and retry.

## Where to improve next

| Current limitation | Next improvement | How to check it |
|---|---|---|
| A page question uses the start of one document. Evidence near the end of a long report can be missed. | Retrieve passages relevant to the question across sections and link each citation back to its position on the page. | Put the answer at the end of a long test article. Verify that the assistant finds and cites it, then try a question the article cannot answer. |
| The panel handles one command on one tab at a time. An analyst comparing two profiles must keep track of the steps. | Let the analyst select two tabs, preview a read-only comparison, and inspect each finding beside its source. | Compare two local profile fixtures, switch tabs mid-task, then cancel. Verify that no other tab was read. |
| Dashboard scans depend on a paired backend with debugger access and site-specific data formats. A change to a platform can invalidate an extraction. | Add versioned, sanitized page fixtures for each platform and score releases on correct results, explicit partial results, and recovery after interruption. | Include empty results, changed markup, missing fields, sign-in prompts, rate limits, and a worker disconnect. Track each outcome separately. |

## Run the extension checks

From the repository root, with the frontend development dependencies installed,
run `node --test "tests/extension/*.test.cjs"` using Node 22 or newer. Browser
tests use Playwright Chromium. To use a local Chrome for Testing installation
for the unpacked-extension test, set `CHROME_TEST_BINARY` to its executable path.
The tests use local pages, simulated model responses, and temporary browser profiles.

## Dashboard connection

This lives only in the **extension copy** of the tool
(`Automation\Brand-Intelligence-extension`). The main tool
(`Automation\Brand-Intelligence-ultimate`) is not changed.

| | Main tool | Extension copy |
|---|---|---|
| Folder | `Brand-Intelligence-ultimate` | `Brand-Intelligence-extension` |
| Address | http://127.0.0.1:8000 | http://127.0.0.1:8001 |
| Database | `brand_intelligence` | `brand_intelligence` (the same one: same clients and profiles) |
| X, Facebook, Instagram, Threads and TikTok, discovery and analysis | pooled accounts, launched browser | **your Chrome, through this extension** |
| Everything else | unchanged | unchanged (same as main tool) |

## One-time setup

1. **Start the extension copy** (the first run installs what it needs). In the
   folder you cloned it into:

   ```powershell
   python run.py
   ```

   No `.env` is needed: out of the box it serves on port 8001 and routes X,
   Facebook, Instagram, Threads and TikTok through this extension. The startup
   banner repeats steps 2 to 4 with this computer's folder path.

   It opens at http://127.0.0.1:8001. **Stop the main tool (8000) first.** The
   two share one database, and a backend that starts while the other is running
   marks the other's scans in progress as interrupted; both would also run the
   nightly scheduled sweep.

2. **Get the pairing token** (in the same folder, in a second window):

   ```powershell
   python -m backend.extension.token
   ```

   Treat it like a password. Anyone holding it could drive your logged-in Chrome
   through this backend.

3. **Load the extension in Chrome:**
   open `chrome://extensions`, switch on **Developer mode** (top right), click
   **Load unpacked**, and pick the `chrome-extension` folder of the extension
   copy.

4. **Pair it:** click the extension's icon (pin it from the puzzle-piece menu if
   it's hidden), then **Settings** in the panel. Paste the token, then click **Save and
   connect**. The page should say **Connected**, and the icon badge should say
   **ON**.

5. **Be logged in to X, Facebook, Instagram, Threads and TikTok** in that Chrome
   (open each site once and check; Threads signs in with your Instagram account
   at threads.com).

You only need to do this once. After that the extension reconnects on its own
whenever the backend is running.

## Using it

Run discovery and analysis from the dashboard at http://127.0.0.1:8001 as
usual, with X, Facebook, Instagram, Threads or TikTok selected. For each keyword or profile:

- a small Chrome window opens, runs the X search (or opens the profile, and if
  needed its replies, reposts and About tabs), takes the evidence screenshot,
  and closes. It never jumps in front of what you're working on;
- Chrome shows a yellow bar: *"Brand-Intel Browser Link started debugging this
  browser"*. That's normal, and websites can't see it. **Don't press Cancel**,
  because that stops the search (the tool then reports the keyword as not
  searched, never as "nothing found");
- try to leave the small window at least partly visible. Chrome slows down
  windows that are completely hidden or minimised, which can make a search
  stall.

Analysis uses **no pooled account**: it reads each profile with your Chrome's
own login. The hourly per-account limit for pooled accounts doesn't apply. The
normal pause between profiles still does.

## What it refuses to do (on purpose)

- **Extension not connected**: X discovery is *skipped* with that reason, never
  searched as "nothing found". X analysis marks every URL "not analysed --
  the Brand-Intel extension is not connected", and they stay owed.
- **Chrome not logged in** (no X `auth_token`/`ct0`, or no Facebook
  `c_user`/`xs` cookie): that platform stops before searching, with "your
  Chrome is not logged in to X" (or Facebook).
- **X shows a login, challenge or rate-limit wall mid-run**: X stops at once,
  and every keyword left is recorded as owed, by name. With only one login
  there's no other account to hand the work to. Analysis does the same with
  the profiles left.
- **A last-post date read from the replies tab** (the account has no original
  post the tool could find) is labelled on the row, so a reply is never passed
  off silently as the last post.

## Privacy and safety

- Dashboard pairing accepts WebSocket addresses on `127.0.0.1` or `localhost`.
  A previously saved remote address must be changed before the extension can connect.
- Only a `chrome-extension://` origin holding the pairing token can connect.
  Ordinary websites can't.
- The dashboard's login check masks cookie values. For Instagram it includes
  a hash of the account identifier so the backend can recognize the account.
- Dashboard commands operate on dedicated worker tabs. Cleanup removes tabs
  by their recorded tab IDs. After upgrading from 0.4, an old worker window
  may remain open because that version recorded only its window ID.
- The side panel operates on the active webpage when you request a command.
  Page excerpts and model answers stay in the browser and are discarded when
  the panel resets.

## Troubleshooting

| Badge | Meaning | Fix |
|---|---|---|
| **ON** | connected | — |
| **OFF** | backend not reachable | start `python run.py` in the extension copy |
| **KEY** | token missing or wrong | run `python -m backend.extension.token` again and paste it |

The dashboard's platform list shows X as not ready (`missing`) whenever the
extension isn't connected. `GET http://127.0.0.1:8001/extension/status`
shows the connection state.

## What's built and what isn't

Built, tested offline, and run live in a real logged-in Chrome (2026-12-10):
- the extension and the backend link
- X **discovery** ("cyfirma": 4 accounts, 7 s) and **analysis** (4 profiles in
  36 s, with screenshots, followers, location, last post, risk rating)
- Facebook **discovery** ("cyfirma", People and Pages: 15 accounts in 18 s)
  and **analysis** (3 Pages in 24 s, with screenshots, followers, last post,
  logo match, location)

X sometimes serves its **new website** to this login, and the copy reads both
the old and the new one:
- the search results and profile data come inside the page, not as separate
  data calls
- dates come as milliseconds (`created_at_ms`)
- the search's "end of results" marker is new

Facebook: a Page whose own posts use its name as a hashtag (#cyfirma) is now
matched to the **Page**, not to the hashtag.

Instagram (built 2026-12-10, tested offline; see below for the live check):
- **Discovery keeps the deep API search** (`fbsearch/topsearch_flat`, about
  35 accounts per keyword instead of the search box's 5). It is sent from an
  instagram.com tab of your Chrome, with the extension swapping in the
  Instagram app's identity for that one address only -- the same swap the
  main tool makes. Your own tabs are never touched.
- Before each deep search it types the keyword into Instagram's search box,
  like a person, as the main tool does.
- **Analysis** reads each profile in your Chrome. The separate "no-login"
  browser the main tool starts first is not used here.
- Your account's **profile-visit limits stay on** (hourly and daily, from the
  settings), because it is your real account. Hitting the daily limit stops
  the run and lists the profiles left as "not analysed", with the reason.
- The extension needs **version 0.2.0 or later** for this (0.2.1 also stops Chrome logging "connection failed" errors while the backend is stopped). After updating the files,
  open `chrome://extensions` and click **Reload** on Brand-Intel Browser
  Link. An older one makes Instagram search fail with that message; it never
  sends the search any other way.

Threads (built 2026-12-10, tested offline):
- Same engines as the main tool, unchanged: the Profiles search on
  threads.com, read off the page as it scrolls, and each profile's own page.
- Threads signs in with the Instagram account, so in your Chrome **Instagram
  and Threads share one profile-visit count** -- the same rule the main tool
  applies to two pooled sessions of one account.
- Chrome not logged in to threads.com stops the run with "your Chrome is not
  logged in to Threads" -- never "found nothing".

TikTok (built 2026-12-10, tested offline; needs extension 0.2.3):
- Same engines as the main tool. One change: the search's "Users" pass, which
  the main tool runs in a separate no-login browser to spare the pooled
  account, runs in your Chrome instead -- no separate browser is started.
- When TikTok refuses a profile page with an empty answer, the extension now
  passes on the HTTP code, so the row says "refused (403)" / "slow down (429)"
  rather than a bare network error.
- **TikTok is banned in India.** From an Indian network TikTok redirects every
  search to /notfound, and the run stops with "TikTok is blocked for this IP"
  (geoblocked) -- never "found nothing". It needs your Chrome to reach TikTok
  from outside India (a VPN or proxy) before it can return results.

## Several Chrome profiles = several accounts in parallel (0.3.0)

Each Chrome profile has its own logins, so each profile with this extension
installed is one more worker. Discovery splits its keywords across them and
analysis splits its profiles, like the main tool spreads work across pooled
accounts.

Set up each extra profile once:
1. In Chrome, click your profile picture (top right) -> **Add** -> create a
   profile (e.g. "Profile B"). It opens in its own window.
2. In that window: log in to the fake X / Facebook / Instagram / Threads /
   TikTok accounts for this profile.
3. Open `chrome://extensions`, turn on **Developer mode**, **Load unpacked**,
   pick this `chrome-extension` folder.
4. Open the extension's options: give it a **name** ("Profile B" -- every
   profile needs a different one), paste the **pairing token** (the same one
   for all profiles), **Save and connect**.
5. Keep that profile's window open (it can be minimised).

How it behaves:
- `GET /extension/status` lists every connected Chrome under `chromes`.
- Each profile counts its own profile visits (Instagram's hourly/daily limits
  apply per profile; Instagram and Threads share one count inside a profile).
- If one profile is logged out, challenged or rate-limited, it stops and its
  keyword / profile goes to the others. Only when the LAST one is stopped does
  the platform stop, with the rest recorded owed by name.
- A profile that is not logged in to a platform cannot work on it: it stops at
  the start and the other profiles take its share.
- Don't log the same fake account into two profiles: the platform would see
  one account on two devices at once -- exactly what this is meant to avoid.

## One Chrome profile per client, clients side by side

With 4 or 5 Chrome profiles connected, each profile works for **one client
at a time** and the Scheduler sweeps **one client per profile at once**.

- **Home profile.** The first time a client is swept it gets a home
  profile: the one with the fewest clients so far. It keeps that home, so
  the same account keeps searching the same client run after run. The
  homes are saved in `session/chrome_homes.json`. To move a client, call
  `PUT /extension/homes/<client_id>` with `{"chrome": "Profile B"}`
  (`{"chrome": ""}` lets the next sweep pick again).
- **Never two clients in one profile.** A sweep takes its home when that is
  free, else any free profile. A profile another client is working in is
  never taken.
- **A lone client still finishes fast.** When only one client is running,
  it also borrows every idle profile. The moment another client needs one,
  the borrowed profile finishes the keyword in its hands and moves over.
  The keywords left stay with the first client's own profile, so none is
  skipped.
- **Logged out? Another profile takes over.** If a profile is logged out of
  a platform (or challenged or rate-limited there), that platform's
  keywords go to another profile that is still logged in. If every other
  profile is busy with another client, the sweep waits for one to come free
  (`EXTENSION_CHROME_WAIT_MINUTES`, default 45) instead of giving up.
- **Nothing is missed.** Whatever still could not be searched is recorded
  as owed, by keyword, and the Scheduler's gap-closing lap comes back for it
  at the end of the run. That lap also runs one client per profile.
- **Pooled platforms keep their pace.** YouTube, Telegram and any platform
  not running through the extension still serve one client at a time,
  whatever the Chrome profiles are doing.
- **Pace per profile.** After each client, a profile rests
  (`SCHEDULER_CLIENT_GAP_SECONDS`) before its next client, exactly as the
  one-at-a-time Scheduler did, and keeps its own working day and persona.

`GET /extension/status` shows which client each profile is working for
(`leases`, with `borrowed: true` for a borrowed one) and every client's home
(`homes`). Set `SCHEDULER_PARALLEL_CLIENTS=1` in `.env` to go back to
one client after another.

For bot detection, the rules from the section above still hold: each
profile is logged in to its own accounts (never the same account in two
profiles), and keep each profile's window open.

## Human-like input and robustness (0.4.0)

Learned from how the Claude and ChatGPT browser extensions drive Chrome
(read from their installed code), plus our own audit:

* **Mouse:** curved, eased paths from where the cursor was (never from the
  top-left corner); clicks land a few pixels off-centre with a real hold;
  every event carries `buttons`, pressure and `pointerType` as a real mouse's
  does. A mousedown with `buttons = 0` is a known automation tell.
* **Scrolling:** ~100 px wheel notches in short flicks with pauses, over the
  content -- not one 1000 px jump.
* **Typing:** uneven, typist-like gaps between keys.
* **One tab per worker:** the next profile opens in the same tab, like a
  person browsing on, instead of a new window for every page.
* **Never stuck:** pop-ups (alert / confirm / "Leave site?") are closed
  automatically; a crashed page fails at once; taking control of a tab times
  out after 10 s; a Chrome that stops pinging for 75 s gets no more work.
* `Runtime.enable` (the classic automation tell) is never called.

## Personas and a working day

Each Chrome profile behaves like one person, the same way every run:

- **Persona** (`backend/extension/persona.py`). Fixed habits drawn from the
  profile's name and this computer's pairing token: typing speed and
  rhythm, an occasional typo taken back with Backspace (the text typed is
  always right), mouse moves timed by Fitts's law with some overshoots, a
  wheel or a trackpad, how often it scrolls back up, and its reading pace.
  Two profiles never share habits.
- **Working day** (`backend/extension/rhythm.py`). Sessions of about 25
  minutes, then a break of about 5. Lunch around 13:00. Working hours
  09:00-21:00 local time. Each profile shifts all of these by its own
  amount. Every tab of one profile takes the same break. A break or lunch is
  waited out, and Stop ends the wait at once.
- **Outside working hours, nothing runs in that profile.** The searches or
  profiles left are reported owed, for example "your Chrome 'Profile A' is
  resting -- outside its working hours; it starts again at 09:07". Another
  profile still in its hours carries on. Schedule sweeps for daytime.
- `GET /extension/status` shows each profile's state (working, break, lunch,
  resting until ...) and the gist of its persona.
- Settings (`backend/.env`): `EXTENSION_ACTIVE_HOURS` (blank = any time),
  `EXTENSION_LUNCH_TIME` (blank = none), `EXTENSION_REST_DAYS` (e.g.
  `sat,sun`), `EXTENSION_SESSION_MINUTES`, `EXTENSION_BREAK_MINUTES`, and
  `EXTENSION_PERSONAS_ENABLED` / `EXTENSION_SESSIONS_ENABLED` to switch
  either off.

## Setting it up on another person's computer

Each person runs their OWN copy of the tool; the extension only talks to
the tool on the same computer (127.0.0.1). Nothing in the repository depends
on a user name, drive or folder: clone it anywhere.

Needs Python 3.11+, Node.js 20+, Google Chrome and MongoDB on
`mongodb://localhost:27017` (or set `MONGO_URI` in `.env`).

1. Get the code: `git clone https://github.com/Saisanjay23/Brand-Intelligence-ultimate-Extention.git`
   (keep it outside OneDrive if you can: `--check` explains why).
2. `python run.py --check`, then `python run.py --setup` (installs everything, builds the dashboard).
3. `python run.py` -- the dashboard is on http://127.0.0.1:8001. No `.env`
   is required; copy `backend/.env.example` to `.env` only to change a
   setting, such as `MONGO_URI`.
4. `python -m backend.extension.token` prints their pairing token (each
   computer makes its own on first use).
5. In each Chrome profile they will use: `chrome://extensions` → Developer
   mode → Load unpacked → the `chrome-extension` folder; open **Settings** in the panel, paste the token,
   give the profile a name, Save and connect. Leave the address empty (it
   means `ws://127.0.0.1:8001/extension/ws`) unless they started the tool
   with another `--port`.
6. Log each profile into its own accounts (never the same account in two).

To turn the extension off and use pooled accounts for every platform, set
`BROWSER_EXTENSION_PLATFORMS=` (empty) in `.env`.
