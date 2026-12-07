---
name: wf-download-youtube-music
description: Interactive, step-by-step YouTube music downloader. Asks the user for the URL, the saving directory, what to download and how many tracks, confirms the plan, then downloads audio-only m4a with yt-dlp, skipping tracks already downloaded, and reports what was saved and what failed. Use when asked to download music, songs, a playlist, a Mix or a channel from YouTube (e.g. "download this playlist into new_music", "grab the music from this YouTube link"), or to retry or top up an earlier download.
argument-hint: [YouTube URL] [saving directory]
---

# Download music from YouTube

Arguments given: $ARGUMENTS

This skill is a guided wizard. Collect the inputs in Part 1 **one question at a time, in order**,
waiting for the answer before asking the next. Skip a question only when its answer was already
given in the arguments or earlier in the conversation, and say what you took it to be. Do not start
downloading until the user has confirmed the summary in step 5.

## Part 1: Ask for the inputs

### Step 1: URL

Ask in plain text: **"Which YouTube URL do you want to download?"** Then wait.

- Accept a video, playlist, Mix (`list=RD...`) or channel (`https://www.youtube.com/@Name`) link.
- If the reply is not a YouTube URL, say so and ask again.
- Do not guess a URL, and do not take one from a `download_*.sh` script without asking.

### Step 2: Saving directory

Ask with AskUserQuestion: **"Where should the music be saved?"**

- First option: the current directory (show its full path).
- Then up to three existing subfolders of `~/Music` (list them with `ls -d ~/Music/*/`).
- The user can pick Other to type any path.

If the chosen directory does not exist, ask whether to create it before going on. If it already
has an `archive.txt`, tell the user this will be a top-up: tracks listed there are skipped.

### Step 3: What to download

Work out the URL type and ask with AskUserQuestion only where there is a real choice:

| URL looks like | Ask |
|---|---|
| has both `v=` and `list=` | "Just this one song, or the whole playlist/Mix?" |
| `list=` only | nothing; it is the whole playlist |
| `@Name` or `/channel/` | "All playlists of this channel (one subfolder each), or all uploads in one folder?" |
| a single video | nothing; it is one song |

### Step 4: How many tracks

Skip this for a single song. Otherwise ask with AskUserQuestion: **"How many tracks?"** with the
options **All**, **First 50**, **First 100**; Other lets the user type a number.

Mention that a YouTube Mix can list close to two thousand items, most of them repeats, and that a
track is roughly 3–4 MB.

### Step 5: Confirm

Show a short summary and ask **"Start the download?"**:

```
URL:        <url>
Save to:    <full path>   (new folder | N tracks already here)
Download:   <one song | whole playlist | channel playlists>
Limit:      <all | first N>
Format:     m4a audio (YouTube format 140)
```

Start only after a yes. If the user changes something, update the summary and confirm again.

## Part 2: Download

1. **Check the tool.** Run `yt-dlp --version` and `command -v node`. A yt-dlp release more than
   about three months old usually fails with HTTP 403 on every track. If it is that old, tell the
   user and upgrade before downloading (see Troubleshooting).

2. **Start the download in the background**, from inside the saving directory:

   ```bash
   cd "<saving dir>" && yt-dlp -f 140 --js-runtimes node '<URL>' \
     --download-archive archive.txt \
     --yes-playlist \
     -o '%(playlist_index)s - %(title)s.%(ext)s'
   ```

   Adjust it to the answers from Part 1:

   | Answer | Change |
   |---|---|
   | one song | `--no-playlist` instead of `--yes-playlist`, and `-o '%(title)s.%(ext)s'` |
   | first N tracks | add `--playlist-end N` |
   | channel, one subfolder per playlist | URL `https://www.youtube.com/@Name/playlists`, and `-o '%(playlist_title)s/%(playlist_index)s - %(title)s.%(ext)s'` |
   | channel, all uploads in one folder | URL `https://www.youtube.com/@Name/videos` |

   - `-f 140` is YouTube's m4a audio stream, so no video is fetched and no conversion runs.
   - Quote the URL in single quotes; it contains `&`.
   - Do not add `>> download.log 2>&1`. The background task already captures the output, and the
     redirect trips the cursor-agent hook.
   - Never delete or edit `archive.txt`.

3. **Check the first few items** once three or four have been attempted. If every one is failing
   with the same error, stop the task and go to Troubleshooting. Do not let it run through
   hundreds of items failing.

4. **Tell the user it has started**, with the total from the log line `Downloading item N of M`
   and a rough size in GB.

## Part 3: Report

When the task finishes, report from the files and the log, not from the exit code. yt-dlp exits
with code 1 if even one track failed, so a "failed" task is usually a mostly successful run.

- the number of `.m4a` files now in the directory and the total size;
- how many items were skipped as `already been recorded in the archive`;
- failures grouped by error, counting unique video IDs;
- any leftover `.part` files.

If tracks were rate-limited, offer to retry them after an hour.

## Troubleshooting

| Symptom in the log | Cause | What to do |
|---|---|---|
| `HTTP Error 403: Forbidden` on nearly every track | yt-dlp is out of date | `python3 -m pip install --user -U 'yt-dlp[default]'`, test one track with `--no-playlist` in a scratch directory, then restart |
| `No supported JavaScript runtime could be found` | no JS runtime selected | keep `--js-runtimes node` on the command |
| `The current session has been rate-limited by YouTube for up to an hour` | too many requests | wait at least an hour, then re-run the same command; the archive skips what is already saved |
| `Video unavailable` | removed, private or region-locked | not retryable; list these in the report |
| `Requested format is not available` | the track has no format 140 | report it; only fall back to `-f bestaudio` if the user wants a different file type |

## Notes

- A Mix (`list=RD...`) is generated per request, so its length and contents change between runs.
  A re-run can add tracks that were not in the earlier listing.
- Re-running the same command in the same directory is always safe: it only fetches what
  `archive.txt` does not list.
- Changing where a `download_*.sh` script saves files means editing the script, which the
  cursor-agent hook blocks. Run the yt-dlp command directly as above instead, and tell the user
  the script itself was not changed.
