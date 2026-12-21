#!/usr/bin/env python3
"""Copy an OpenClaw tech role's workspace docs to a new role, substituting the role name.

Copies only the runbook files (no run history, memories, backups or dreams),
creates the empty working directories, and rewrites the three case variants of
the source role name. Other roles' names that merely contain the source name
(techXX when the source is techX) are left untouched.

It does NOT write observer.conf or touch openclaw.json — those need values
that only the caller knows. Refuses to run if the destination exists.

Usage:
  duplicate_role.py --source techX --new techMacTech [--workspaces DIR] [--dry-run]
"""
import argparse
import os
import re
import sys

DOCS = ("AGENTS.md", "IDENTITY.md", "SOUL.md", "USER.md", "ROLE.md",
        "MONITORING.md", "TASK_SUBMISSION_TEMPLATE.md", "mempalace.yaml")
DIRS = ("memory", "runs", "skills", "a2a", ".learnings")


def variants(name):
    """(as-written, Capitalised, lowercase) e.g. techX, TechX, techx."""
    return name, name[0].upper() + name[1:], name.lower()


def converter(source, new, sibling_names):
    src, dst = variants(source), variants(new)
    # Protect longer role names that contain the source name, and memory-note
    # links that point at the source role's own history.
    keep = set()
    for sib in sibling_names:
        if sib.lower() != source.lower() and source.lower() in sib.lower():
            keep.update(variants(sib))
    pattern_keep = re.compile(r"\[\[[^\]]*" + re.escape(src[2]) + r"[^\]]*\]\]")

    def convert(text):
        held = []

        def hold(match):
            held.append(match.group(0))
            return "\x00%d\x00" % (len(held) - 1)

        text = pattern_keep.sub(hold, text)
        for k in sorted(keep, key=len, reverse=True):
            text = re.sub(re.escape(k), hold, text)
        for old, repl in zip(src, dst):
            text = text.replace(old, repl)
        return re.sub("\x00(\\d+)\x00", lambda m: held[int(m.group(1))], text)

    return convert


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", required=True, help="existing role directory name, e.g. techX")
    ap.add_argument("--new", required=True, help="new role name, e.g. techMacTech")
    ap.add_argument("--workspaces", default=os.path.expanduser("~/.openclaw/workspaces"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    src_dir = os.path.join(args.workspaces, args.source)
    dst_dir = os.path.join(args.workspaces, args.new)
    if not os.path.isdir(src_dir):
        sys.exit("error: source workspace not found: " + src_dir)
    if os.path.exists(dst_dir):
        sys.exit("error: destination already exists: " + dst_dir)
    siblings = [d for d in os.listdir(args.workspaces) if os.path.isdir(os.path.join(args.workspaces, d))]
    if any(s.lower() == args.new.lower() for s in siblings):
        sys.exit("error: a role whose name differs from %r only by case already exists" % args.new)

    convert = converter(args.source, args.new, siblings)
    missing = [f for f in DOCS if not os.path.isfile(os.path.join(src_dir, f))]
    if missing:
        print("warning: source has no " + ", ".join(missing), file=sys.stderr)

    if not args.dry_run:
        os.makedirs(dst_dir, mode=0o700)
        for d in DIRS:
            os.makedirs(os.path.join(dst_dir, d))
    for f in DOCS:
        path = os.path.join(src_dir, f)
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as fh:
            text = convert(fh.read())
        left = len(re.findall(re.escape(args.source) + r"(?![A-Za-z])", text))
        print("%-30s %7d chars, %d untouched mention(s) of %s" % (f, len(text), left, args.source))
        if not args.dry_run:
            with open(os.path.join(dst_dir, f), "w", encoding="utf-8") as fh:
                fh.write(text)
    print(("would create " if args.dry_run else "created ") + dst_dir)


if __name__ == "__main__":
    main()
