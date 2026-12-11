---
name: tl-open-url-in-chrome-profile
description: "Open a URL in the user's real, already-signed-in Google Chrome under a specific profile — by default the jincheng.wu@olaparty.sg work account (Profile 7 on this Mac) — so pages behind a company login (Claude Design links, Google Docs, Figma, Lanhu, Sentry, internal dashboards) load with that account's session. Resolves an account email or profile directory to Chrome's profile directory from Local State, launches Chrome with --profile-directory, then reports the window and tab it landed in. Use when a link needs the work login, when Playwright or WebFetch lands on a sign-in page, when the Claude in Chrome extension is not connected, or when asked to 用 jincheng.wu 的 Chrome 打开, 用工作账号打开链接, open this link in my work Chrome / in profile X, or invoked as /tl-open-url-in-chrome-profile."
compatibility: "macOS (open -a + AppleScript for tab lookup) and Linux (google-chrome --profile-directory). Python 3 standard library only. Reads Chrome's Local State for profile names and account emails only — never cookies, passwords or tokens."
---

# Open a URL in Chrome with a specific profile

A headless browser (Playwright, WebFetch) has no session, so anything behind the company
login redirects to a sign-in page — and signing in on the user's behalf is not allowed. The
user's own Chrome already has the session, in one particular profile. This skill opens the
URL **there**, in the right profile, and lets the browser do all the authenticating.

Default profile: **`jincheng.wu@olaparty.sg`** (Chrome `Profile 7`, display name "Person 2",
on this Mac). Override with `--profile` or the `CHROME_PROFILE` environment variable.

## Use

Run from the repo root:

```bash
S=~/.claude/skills/tl-open-url-in-chrome-profile/scripts/open_url.py

python3 $S open "<URL>"                               # default: jincheng.wu@olaparty.sg
python3 $S open "<URL>" --profile "Profile 9"         # by directory
python3 $S open "<URL>" --profile someone@example.com # by account email
python3 $S open "<URL>" --new-tab                     # launch even if a tab already shows it
python3 $S profiles                                   # every directory → account
```

Quote the URL — `&` and `?` are shell metacharacters.

Output is one JSON line:

```json
{"url": "...", "profile": "Profile 7", "account": "jincheng.wu@olaparty.sg",
 "reused": false, "window_id": 688434790, "tab_index": 24}
```

`reused: true` means a tab already showed exactly that URL and was brought to the front
instead of opening a duplicate. `window_id`/`tab_index` (macOS) address that tab in
AppleScript for any follow-up. A `warning` with null ids means Chrome launched but no tab
shows the exact URL — usually a redirect (often to a login page: the profile is signed out)
or a slow load; check the window before assuming it worked.

## How it works

1. **Profile → directory.** Chrome profiles are directories (`Default`, `Profile 7`, …).
   The account behind each is in `~/Library/Application Support/Google/Chrome/Local State`
   (Linux: `~/.config/google-chrome/Local State`) under
   `profile.info_cache.<dir>.user_name`. `--profile` matches a directory name exactly, or an
   account email case-insensitively. An email that matches no profile, or several, is an
   error with the full table printed — **never guess**: the wrong profile means the wrong
   account, and a page that "works" but shows another org's data.
   Several profiles have a display name but **no account** (`olaparty.sg` ×3 here); they
   cannot be selected by email — pass the directory.
2. **Launch.** macOS: `open -n -a "Google Chrome" --args --profile-directory=<dir> <url>`.
   Plain `open -a Chrome <url>` cannot choose a profile — it hands the URL to whichever
   window is in front. Linux: `google-chrome --profile-directory=<dir> <url>`, detached.
3. **Find the tab** (macOS). AppleScript lists every window's tabs; the script polls for
   up to 15 s for the URL, then activates that tab and window.

## Limits

* **AppleScript sees windows and tabs, not profiles.** Tab reuse matches on URL alone, so if
  the same URL is already open in a *different* profile's window, that tab is reused. Pass
  `--new-tab` when the account matters and you are not sure.
* **No page access by default.** The script only opens the page. Reading it needs one of:
  * The Claude in Chrome extension (`mcp__claude-in-chrome__*`), if connected — the best route.
  * AppleScript `execute javascript` against `window_id`/`tab_index`. Requires Chrome
    **View → Developer → Allow JavaScript from Apple Events**. Cannot read cross-origin
    iframes: a Claude Design page renders its content in a `*.claudeusercontent.com`
    iframe, so the top document only shows the banner text. Opening the iframe's origin
    in its own tab returns 404 — the preview needs a token minted by the parent page.
  * Screenshots: bring the window forward and `screencapture -x -R<x,y,w,h> file.png`
    (the terminal needs Screen Recording permission), then view with `Read`. To page through
    a long canvas, post scroll-wheel events (a few lines of Swift with
    `CGEvent(scrollWheelEvent2Source:…)`); Page Down stops working once focus leaves the
    iframe, and a large upward scroll can pan a design canvas into empty space — reload
    the tab to reset.
* **Opening a page is a visible action** in the user's own browser. Do not submit forms,
  click irreversible controls, or type credentials in a page opened this way; the general
  browser-safety rules still apply.

## Related

* `.claude/tools/agent-harness/cli_anything/sentry_issues/core/chrome.py` — the same profile
  resolution plus `execute_javascript_in_tab`, used by `pz-wf-analyze-sentry-issue`.
* `pz-wf-convert-claude-design-to-figma` — opens Claude Design links this way when the extension is down.
