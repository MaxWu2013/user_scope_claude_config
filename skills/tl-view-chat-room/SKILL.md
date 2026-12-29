---
name: tl-view-chat-room
description: "Pick a running chat room (from or-host-chat-room) and open its read-only tiled tmux viewer: one pane per peer, the supervisor window and the room log. Lists rooms with view_room.sh --list, asks which room when several are running, builds the viewer session and tells the user how to attach; can also close a viewer. Use when asked to view / watch / look at / open a chat room, 看房间, 看看会议进展, pick which room to view, list running rooms, close a room viewer, or invoked as /tl-view-chat-room [room] [--kill] [--list]."
compatibility: "macOS/Linux. Requires tmux and bash. Uses ~/.claude/skills/or-host-chat-room/scripts/view_room.sh; rooms live under $CHAT_ROOM_HOME (default /tmp/chat-room)."
argument-hint: "[room] [--kill] [--list]"
---

# View a chat room

Wraps `~/.claude/skills/or-host-chat-room/scripts/view_room.sh`. The viewer is read-only:
nothing typed in it reaches the peers, and closing it never stops the room.

Claude's Bash tool has no terminal, so Claude cannot attach the user to tmux. Claude
builds the viewer session; the user attaches in their own terminal.

```bash
VR=~/.claude/skills/or-host-chat-room/scripts/view_room.sh
```

## Arguments

`$ARGUMENTS` may hold a room name, `--kill` (close a viewer), `--list` (only list), or nothing.

## Steps

1. **List rooms.** Run `bash "$VR" --list`. Each line is
   `<room>\t<running|stopped>\t<k> peers\t<viewer open|->`, newest first.
   - No lines: say no chat rooms were found under `${CHAT_ROOM_HOME:-/tmp/chat-room}` and stop.
   - With `--list`: show the rooms as a short table and stop.

2. **Choose the room.**
   - A room name was given: use it. If it is not in the list, say so and show the list.
   - View mode: candidates are the `running` rooms. With `--kill`: candidates are rooms
     whose 4th field is `viewer open`.
   - No candidates: say so (view: list any stopped rooms; kill: "no viewer sessions") and stop.
   - One candidate: use it without asking.
   - Several: ask with AskUserQuestion, one option per room, newest first, label = room name,
     description = `<k> peers` plus `viewer already open` when it is. At most 4 options; when
     there are more, offer the 4 newest and say the user can type another room name via "Other".

3. **Act.**
   - View:
     ```bash
     env -u TMUX bash "$VR" "<room>" </dev/null
     ```
     The script builds the `view-<room>` session (it replaces an existing viewer of that
     room), then its final `tmux attach` fails with "not a terminal". That failure is
     expected. Confirm success with `tmux has-session -t "<viewer>"`. The viewer name is
     `view-<room>` cut to 40 characters.
   - Kill: `bash "$VR" --kill "<room>"` and report its output.

4. **Tell the user how to look.** Give the exact command for the viewer that was built:
   - Another terminal: `tmux attach -t <viewer>`
   - Already inside tmux: `tmux switch-client -t <viewer>`
   - Also mention that running `view_room.sh` with no arguments in their own terminal shows
     the same room menu and attaches directly.
   Close it later with `/tl-view-chat-room --kill <room>`.

## Notes

- Do not run `view_room.sh` with `TMUX` set from Claude: its `switch-client` would move the
  user's tmux client away from this Claude session.
- Two room names that share their first 35 characters share one viewer name; viewing one
  replaces the other's viewer.
