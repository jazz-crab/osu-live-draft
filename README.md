# osu! Live Draft

Turn osu! replays into beatmap drafts: play the song, hit `F2`, get a ready-to-import `.osz` with your presses snapped to the timing grid.

A small stand-in for "live mapping" in osu!(lazer), which [still doesn't have it](https://github.com/ppy/osu/issues/6608).

## What it does

1. Reads a taiko replay (`.osr`) exported from osu!(lazer).
2. Finds the matching beatmap (`.osu`) in lazer's file store by MD5.
3. Finds the song's audio file by its ID3 tags.
4. Turns every key press into a hit circle, snaps it to the song's timing grid (1/4 by default), and maps centre keys to **don** and rim keys to **kat**.
5. Packages a new difficulty `... (Live Draft)` into an `.osz` you can drag into osu!.

## Requirements

- Python 3.10+ (no third-party packages)
- osu!(lazer) with at least one exported replay (`F2` on the results screen)

## Quick start

```bash
python live_draft.py --gui
```

In the GUI: press **«Конвертировать последний реплей»**, or tick **«Следить за экспортом»** so every new `F2` export is converted automatically.

Command line:

```bash
# convert the newest exported replay
python live_draft.py --replay "%APPDATA%/osu/exports/my replay.osr"

# watch the exports folder and auto-convert everything new
python live_draft.py --watch

# finer grid, and open the .osz when done
python live_draft.py --watch --divisor 6 --open
```

The generated `.osz` files go to `~/Downloads/osu-live-drafts` by default (`--out-dir` to change).

## Autostart

The GUI has a **«Автозапуск с Windows»** checkbox. It creates/removes a small `.cmd` in the Windows Startup folder that runs `--watch`. After that, the workflow is: play → `F2` → the draft appears in the output folder (add `--open` if you want osu! to import it right away).

## Limitations

- osu!taiko replays only for now.
- Big notes (big don/kat) are not generated; add them by hand.
- One note per snapped tick: overlapping presses are merged.
- The draft is a draft. Expect to clean up patterns, missing kat, and stray notes in the editor.
- Audio auto-detection can be ambiguous: osu!'s file store keeps files by content hash and doesn't preserve which audio belongs to which `.osu`. When several candidates match, the tool refuses instead of guessing. Pick the audio manually in the GUI, or pass `--audio path/to/song.mp3`. The easiest way to get the exact audio is to open the beatmap in the lazer editor and use `File > Edit externally` - the song file is in that folder.
- If the beatmap isn't found (e.g. you play osu!stable maps), pass `--songs-dir path/to/osu!/Songs`.

## Why not a button inside osu!?

osu! doesn't expose a plugin API for the editor UI, so injecting a button isn't possible without patching the client. The closest thing is the watcher: `F2` in osu! is the button.

## License

MIT
