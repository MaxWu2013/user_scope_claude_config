#!/usr/bin/env bash
# Create detached git worktrees for each (role, branch) in a parsed meeting config.
# Never switches, merges into, or writes the real checkout. Fetch updates remote
# refs only. Usage: prepare_worktrees.sh --room ROOM --config-json PATH [--dry-run]
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=/dev/null
. "$SKILL_DIR/scripts/_lib.sh"

ROOM=""; JSON=""; DRY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --room)        ROOM="${2:-}"; shift 2;;
    --config-json) JSON="${2:-}"; shift 2;;
    --dry-run)     DRY=1; shift;;
    -h|--help)     sed -n '2,4p' "$0"; exit 0;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$ROOM" ] || { echo "FATAL: --room is required" >&2; exit 2; }
[ -n "$JSON" ] || { echo "FATAL: --config-json is required" >&2; exit 2; }
validate_room_name "$ROOM"

STATE="$(room_state_dir "$ROOM")"
[ -d "$STATE" ] || { echo "FATAL: no state dir $STATE — run open_room.sh first" >&2; exit 1; }

if [ "$JSON" = "-" ]; then
  JSON_TEXT="$(cat)"
else
  [ -f "$JSON" ] || { echo "FATAL: config JSON not found: $JSON" >&2; exit 1; }
  JSON_TEXT="$(cat "$JSON")"
fi

ROLES_TSV="$(python3 -I -c '
import json, sys
data = json.loads(sys.stdin.read())
parts = [data["host"]] + list(data.get("attendees") or [])
for p in parts:
    branches = ",".join(p.get("branches") or [])
    fields = [
        p.get("role") or "",
        p.get("name") or "",
        p.get("workspace") or "",
        p.get("kind") or "",
        branches,
    ]
    if any("\t" in f or "\n" in f for f in fields):
        sys.stderr.write("refusing tab/newline in participant fields\n")
        sys.exit(2)
    sys.stdout.write("\t".join(fields) + "\n")
' <<<"$JSON_TEXT")"

WT_ROOT="$(room_worktree_root "$ROOM")"
TSV="$STATE/worktrees.tsv"
if [ "$DRY" = 0 ]; then
  : > "$TSV"
fi

# Fetch origin/<branch> in a repo. Never merges. Tolerate missing remote / offline.
fetch_branch() {
  local repo="$1" branch="$2"
  if [ "$DRY" = 1 ]; then
    echo "WOULD fetch origin $branch in $repo"
    return 0
  fi
  if ! git -C "$repo" remote get-url origin >/dev/null 2>&1; then
    echo "OK    $(basename "$repo") — no origin; using local refs for $branch"
    return 0
  fi
  if GIT_TERMINAL_PROMPT=0 git -C "$repo" fetch --quiet --no-tags origin "$branch" 2>/dev/null; then
    echo "OK    $(basename "$repo") — fetched origin/$branch"
  else
    echo "WARN  $(basename "$repo") — fetch origin $branch failed (offline / no remote branch); using local refs"
  fi
}

resolve_ref() {
  local repo="$1" branch="$2"
  if git -C "$repo" show-ref --verify --quiet "refs/heads/$branch"; then
    printf '%s\n' "$branch"
    return 0
  fi
  if git -C "$repo" show-ref --verify --quiet "refs/remotes/origin/$branch"; then
    printf '%s\n' "origin/$branch"
    return 0
  fi
  return 1
}

# Default branch names in order: origin/HEAD's target, then main, then master.
# Each name is resolved as local or origin/<name> by resolve_ref.
default_branch_candidates() {
  local repo="$1" head target
  if head="$(git -C "$repo" symbolic-ref --quiet refs/remotes/origin/HEAD 2>/dev/null)"; then
    target="${head#refs/remotes/origin/}"
    if [ -n "$target" ] && [ "$target" != "$head" ]; then
      printf '%s\n' "$target"
    fi
  elif head="$(git -C "$repo" rev-parse --abbrev-ref origin/HEAD 2>/dev/null)"; then
    target="${head#origin/}"
    if [ -n "$target" ] && [ "$target" != "HEAD" ] && [ "$target" != "$head" ]; then
      printf '%s\n' "$target"
    fi
  fi
  printf '%s\n' "main"
  printf '%s\n' "master"
}

resolve_default_branch() {
  local repo="$1" cand
  while IFS= read -r cand; do
    [ -n "$cand" ] || continue
    if resolve_ref "$repo" "$cand" >/dev/null; then
      printf '%s\n' "$cand"
      return 0
    fi
  done <<EOF
$(default_branch_candidates "$repo")
EOF
  return 1
}

record_wt() {
  local role="$1" branch="$2" child="$3" path="$4" ref="$5" sha="$6" fallback="${7:-no}"
  if [ "$DRY" = 1 ]; then
    return 0
  fi
  # Tab is IFS whitespace: an empty child field would collapse on read. Use "-".
  [ -n "$child" ] || child="-"
  if [ "$fallback" = "yes" ]; then
    fallback="yes"
  else
    fallback="no"
  fi
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$role" "$branch" "$child" "$path" "$ref" "$sha" "$fallback" >> "$TSV"
}

add_worktree() {
  local repo="$1" role="$2" branch="$3" child="$4" dest="$5"
  local fallback="${6:-no}"
  local want="${7:-}"
  local ref sha name
  name="$(basename "$repo")"
  [ -n "$want" ] || want="$branch"
  if ! ref="$(resolve_ref "$repo" "$want")"; then
    echo "SKIP  $name — no branch '$want' (local or origin/$want)"
    return 1
  fi
  if [ "$DRY" = 1 ]; then
    echo "WOULD worktree add --detach $dest $ref  (from $repo)"
    return 0
  fi
  if [ -e "$dest" ]; then
    if git -C "$dest" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
      sha="$(git -C "$dest" rev-parse HEAD)"
      echo "OK    reuse worktree $dest @ $sha"
      record_wt "$role" "$branch" "$child" "$dest" "$ref" "$sha" "$fallback"
      return 0
    fi
    echo "WARN  $dest exists and is not a git worktree; skipped" >&2
    return 1
  fi
  mkdir -p "$(dirname "$dest")"
  if ! git -C "$repo" worktree add --detach "$dest" "$ref" >/dev/null 2>&1; then
    echo "WARN  worktree add failed: $dest $ref" >&2
    return 1
  fi
  sha="$(git -C "$dest" rev-parse HEAD)"
  echo "OK    worktree $dest  $ref @ $sha"
  record_wt "$role" "$branch" "$child" "$dest" "$ref" "$sha" "$fallback"
}

prepare_single() {
  local role="$1" workspace="$2" branches="$3"
  local b slug dest
  IFS=',' read -r -a blist <<< "$branches"
  for b in "${blist[@]}"; do
    [ -n "$b" ] || continue
    fetch_branch "$workspace" "$b"
    slug="$(slugify "$b" 40)"
    dest="$WT_ROOT/$role/$slug"
    add_worktree "$workspace" "$role" "$b" "" "$dest" || true
  done
}

prepare_group() {
  local role="$1" workspace="$2" branches="$3"
  local d found=0 b slug dest child any=0 def
  for d in "$workspace"/*/; do
    [ -d "$d" ] || continue
    d="${d%/}"
    is_git_repo "$d" || { echo "SKIP  $(basename "$d") — not a git repo"; continue; }
    found=1
    child="$(basename "$d")"
    IFS=',' read -r -a blist <<< "$branches"
    any=0
    for b in "${blist[@]}"; do
      [ -n "$b" ] || continue
      fetch_branch "$d" "$b"
      slug="$(slugify "$b" 40)"
      dest="$WT_ROOT/$role/$slug/$child"
      if resolve_ref "$d" "$b" >/dev/null; then
        if add_worktree "$d" "$role" "$b" "$child" "$dest" "no"; then
          any=1
        fi
        continue
      fi
      def=""
      if def="$(resolve_default_branch "$d")"; then
        echo "FALLBACK $child: $b missing → $def"
        fetch_branch "$d" "$def"
        if add_worktree "$d" "$role" "$b" "$child" "$dest" "yes" "$def"; then
          any=1
        fi
      else
        echo "SKIP  $child — no branch '$b'"
      fi
    done
    if [ "$any" = 0 ]; then
      echo "SKIP  $child — none of the requested branches exist"
    fi
  done
  if [ "$found" = 0 ]; then
    echo "WARN  $role — group workspace has no git children: $workspace"
  fi
}

if [ -z "$ROLES_TSV" ]; then
  echo "FATAL: no participants in config JSON" >&2
  exit 1
fi

while IFS=$'\t' read -r role name workspace kind branches || [ -n "${role:-}" ]; do
  [ -n "${role:-}" ] || continue
  echo "--- $role ($name, $kind) $workspace ---"
  case "$kind" in
    docs)
      echo "OK    $role — docs workspace, no worktree; peer reads $workspace"
      ;;
    single)
      prepare_single "$role" "$workspace" "$branches"
      ;;
    group)
      prepare_group "$role" "$workspace" "$branches"
      ;;
    *)
      echo "WARN  $role — unknown kind '$kind'; treating as docs"
      echo "OK    $role — no worktree; peer reads $workspace"
      ;;
  esac
done <<EOF
$ROLES_TSV
EOF

if [ "$DRY" = 0 ]; then
  echo
  echo "worktrees.tsv: $TSV"
fi
