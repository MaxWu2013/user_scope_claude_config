#!/usr/bin/env python3
"""Open a URL in the user's real Chrome, in a specific profile.

Chrome profiles are directories ("Default", "Profile 7"); the Google account
behind each is recorded in Chrome's ``Local State`` under
``profile.info_cache.<dir>.user_name``. This script maps an account email (or a
directory name) to its directory, then launches Chrome with
``--profile-directory`` so the URL opens in that profile's signed-in session.

Subcommands:
  profiles                 list every profile directory and its account
  open URL [--profile P]   open URL in profile P (email or directory)

Nothing here reads cookies, passwords or tokens: the browser stays the only
thing that authenticates.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_PROFILE = os.environ.get("CHROME_PROFILE", "jincheng.wu@olaparty.sg")
TAB_WAIT_S = 15.0
POLL_S = 0.5


def user_data_dir() -> Path:
    if platform.system() == "Darwin":
        return Path.home() / "Library/Application Support/Google/Chrome"
    return Path.home() / ".config/google-chrome"


def list_profiles() -> list[dict]:
    local_state = user_data_dir() / "Local State"
    if not local_state.is_file():
        sys.exit(f"error: {local_state} not found - open Google Chrome once so it creates a profile")
    data = json.loads(local_state.read_text(encoding="utf-8", errors="replace"))
    cache = (data.get("profile") or {}).get("info_cache") or {}
    rows = [
        {"directory": d, "name": v.get("name", ""), "account": v.get("user_name", "")}
        for d, v in cache.items()
    ]

    def key(row: dict) -> tuple:
        d = row["directory"]
        if d == "Default":
            return (0, 0, d)
        if d.startswith("Profile ") and d[8:].isdigit():
            return (1, int(d[8:]), d)
        return (2, 0, d)

    return sorted(rows, key=key)


def resolve_profile(selector: str) -> dict:
    profiles = list_profiles()
    table = "\n".join(f"  {p['directory']:<12} name={p['name']!r} account={p['account']!r}" for p in profiles)
    for p in profiles:
        if p["directory"] == selector:
            return p
    matches = [p for p in profiles if p["account"].lower() == selector.lower()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        sys.exit(f"error: account {selector!r} matches several profiles; pass a directory instead:\n{table}")
    sys.exit(f"error: no Chrome profile matched {selector!r}. Known profiles:\n{table}")


def _osascript(script: str) -> str:
    done = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else ""


def find_tab_mac(url: str) -> tuple[int, int] | None:
    """Return (window id, 1-based tab index) of a tab already showing ``url``."""
    script = (
        'set out to ""\n'
        "set TB to character id 9\n"
        "set LF to character id 10\n"
        'tell application "Google Chrome"\n'
        "  repeat with w in windows\n"
        "    set i to 0\n"
        "    repeat with t in tabs of w\n"
        "      set i to i + 1\n"
        '      set out to out & (id of w) & TB & i & TB & (URL of t) & LF\n'
        "    end repeat\n"
        "  end repeat\n"
        "end tell\n"
        "return out"
    )
    want = url.rstrip("/")
    for line in _osascript(script).splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3 and parts[2].rstrip("/") == want:
            return int(parts[0]), int(parts[1])
    return None


def activate_tab_mac(window_id: int, tab_index: int) -> None:
    _osascript(
        'tell application "Google Chrome"\n'
        f"  set w to (first window whose id is {window_id})\n"
        f"  set active tab index of w to {tab_index}\n"
        "  set index of w to 1\n"
        "  activate\n"
        "end tell"
    )


def open_mac(url: str, directory: str, reuse: bool) -> dict:
    if reuse:
        found = find_tab_mac(url)
        if found:
            activate_tab_mac(*found)
            return {"reused": True, "window_id": found[0], "tab_index": found[1]}
    done = subprocess.run(
        ["open", "-n", "-a", "Google Chrome", "--args", f"--profile-directory={directory}", url],
        capture_output=True, text=True,
    )
    if done.returncode != 0:
        sys.exit(f"error: Chrome refused to open the URL: {done.stderr.strip() or done.returncode}")
    deadline = time.monotonic() + TAB_WAIT_S
    while time.monotonic() < deadline:
        found = find_tab_mac(url)
        if found:
            activate_tab_mac(*found)
            return {"reused": False, "window_id": found[0], "tab_index": found[1]}
        time.sleep(POLL_S)
    # The URL may have redirected (e.g. to a login page); the launch itself succeeded.
    return {"reused": False, "window_id": None, "tab_index": None,
            "warning": "launched, but no tab with exactly this URL was found (redirect or still loading)"}


def open_linux(url: str, directory: str) -> dict:
    binary = next((b for b in ("google-chrome", "google-chrome-stable", "chromium") if shutil.which(b)), None)
    if not binary:
        sys.exit("error: google-chrome not found on PATH")
    subprocess.Popen([binary, f"--profile-directory={directory}", url],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return {"reused": False, "window_id": None, "tab_index": None}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("profiles", help="list Chrome profiles and their accounts")
    p_open = sub.add_parser("open", help="open a URL in a profile")
    p_open.add_argument("url")
    p_open.add_argument("--profile", default=DEFAULT_PROFILE,
                        help=f"account email or profile directory (default: {DEFAULT_PROFILE}; env CHROME_PROFILE)")
    p_open.add_argument("--new-tab", action="store_true",
                        help="always launch, even if a tab already shows this URL")
    args = parser.parse_args()

    if args.cmd == "profiles":
        for p in list_profiles():
            print(f"{p['directory']:<12} name={p['name']!r} account={p['account']!r}")
        return

    profile = resolve_profile(args.profile)
    if platform.system() == "Darwin":
        result = open_mac(args.url, profile["directory"], reuse=not args.new_tab)
    else:
        result = open_linux(args.url, profile["directory"])
    print(json.dumps({"url": args.url, "profile": profile["directory"],
                      "account": profile["account"], **result}, ensure_ascii=False))


if __name__ == "__main__":
    main()
