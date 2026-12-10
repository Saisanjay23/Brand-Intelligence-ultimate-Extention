# Brand-Intel Browser Link (Chrome extension)

Runs Brand Intelligence **X (Twitter), Facebook, Instagram, Threads and TikTok discovery
and analysis** inside your own, everyday Chrome, using the logins that Chrome already has. No cookies are exported and
no separate browser is launched.

This lives only in the **extension copy** of the tool
(`Automation\Brand-Intelligence-extension`). The main tool
(`Automation\Brand-Intelligence-ultimate`) is not changed.

| | Main tool | Extension copy |
|---|---|---|
| Folder | `Brand-Intelligence-ultimate` | `Brand-Intelligence-extension` |
| Address | http://127.0.0.1:8000 | http://127.0.0.1:8001 |
| Database | `brand_intelligence` | `brand_intelligence_ext` (separate, starts empty) |
| X, Facebook, Instagram, Threads and TikTok, discovery and analysis | pooled accounts, launched browser | **your Chrome, through this extension** |
| Everything else | unchanged | unchanged (same as main tool) |

## One-time setup

1. **Start the extension copy** (the first run installs what it needs):

   ```powershell
   cd "$env:USERPROFILE\OneDrive - CYFIRMA INDIA PRIVATE LIMITED\Automation\Brand-Intelligence-extension"
   python run.py
   ```

   It opens at http://127.0.0.1:8001. The main tool can keep running on 8000 at
   the same time.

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
   it's hidden). Its options page opens. Paste the token, then click **Save and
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

- It talks only to the backend on this computer (`ws://127.0.0.1:8001`).
- Only a `chrome-extension://` origin holding the pairing token can connect.
  Ordinary websites can't.
- To check you're logged in, it reads only cookie *names*. Every value is
  replaced with `set` before it leaves Chrome, so your session tokens never
  reach the backend, its logs or its database.
- It only takes control of the tabs it opens itself, never your own tabs.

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

## Setting it up on another person's computer

Each person runs their OWN copy of the tool; the extension only talks to
the tool on the same computer (127.0.0.1).

1. Get the code: `git clone https://github.com/Saisanjay23/Brand-Intelligence-ultimate-Extention.git`
2. `python run.py --check`, then `python run.py --setup` (installs everything, builds the dashboard).
3. Copy `backend/.env.example` to `backend/.env`. Set `MONGO_URI` to their
   database, and uncomment the three Chrome-extension lines at the bottom.
4. `python run.py` -- the dashboard is on http://127.0.0.1:8001.
5. `python -m backend.extension.token` prints their pairing token (each
   computer has its own).
6. In each Chrome profile they will use: `chrome://extensions` → Developer
   mode → Load unpacked → the `chrome-extension` folder; paste the token,
   give the profile a name, Save and connect.
7. Log each profile into its own accounts (never the same account in two).
