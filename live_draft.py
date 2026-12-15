#!/usr/bin/env python3
"""osu! Live Draft - turn osu! replays into beatmap drafts.

Watches osu!(lazer)'s export folder (or any replay folder), converts new
taiko replays into a new difficulty snapped to the song's timing grid,
and packages it as an .osz ready to drop into osu!.

No third-party dependencies. Python 3.10+.
"""

from __future__ import annotations

import argparse
import hashlib
import lzma
import os
import re
import struct
import subprocess
import sys
import threading
import time
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

APP_NAME = "osu! Live Draft"
VERSION = "0.1.0"

# legacy replay key bits
BIT_M1, BIT_M2, BIT_K1, BIT_K2 = 1, 2, 4, 8
# taiko: centre keys make don, rim keys make kat
DON_BITS = {BIT_M1, BIT_K1}
KAT_BITS = {BIT_M2, BIT_K2}

DON, KAT = "don", "kat"

# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------


def default_lazer_dir() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home())) / "osu"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "osu"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "osu"


def default_output_dir() -> Path:
    downloads = Path.home() / "Downloads"
    base = downloads if downloads.is_dir() else Path.home()
    return base / "osu-live-drafts"


def startup_dir() -> Path:
    return Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def script_path() -> Path:
    return Path(__file__).resolve()


# ---------------------------------------------------------------------------
# .osr replay parsing
# ---------------------------------------------------------------------------


@dataclass
class Replay:
    mode: int
    player: str
    beatmap_md5: str
    presses: list[tuple[int, int]] = field(default_factory=list)  # (time ms, key bit)

    @property
    def is_taiko(self) -> bool:
        return self.mode == 1


def _read_string(data: bytes, pos: int) -> tuple[str, int]:
    if data[pos] == 0:
        return "", pos + 1
    if data[pos] != 0x0B:
        raise ValueError("bad .osr string")
    pos += 1
    length = shift = 0
    while True:
        b = data[pos]
        pos += 1
        length |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            break
    return data[pos:pos + length].decode("utf-8"), pos + length


def parse_replay(path: Path) -> Replay:
    data = path.read_bytes()
    pos = 0

    def take(fmt: str):
        nonlocal pos
        value = struct.unpack_from(fmt, data, pos)[0]
        pos += struct.calcsize(fmt)
        return value

    mode = data[pos]
    pos += 1
    take("<i")  # game version
    beatmap_md5, pos = _read_string(data, pos)
    player, pos = _read_string(data, pos)
    _replay_md5, pos = _read_string(data, pos)
    for _ in range(5):  # 300/100/50/geki/katu
        take("<H")
    take("<H")  # miss
    take("<i")  # score
    take("<H")  # max combo
    take("<B")  # perfect
    take("<i")  # mods
    _life, pos = _read_string(data, pos)
    take("<q")  # timestamp
    replay_len = take("<i")
    raw = data[pos:pos + replay_len]

    try:
        text = lzma.decompress(raw, format=lzma.FORMAT_ALONE).decode("ascii", "replace")
    except lzma.LZMAError:
        text = lzma.decompress(raw).decode("ascii", "replace")

    presses: list[tuple[int, int]] = []
    t = 0
    prev = 0
    for event in text.split(","):
        parts = event.split("|")
        if len(parts) < 4:
            continue
        try:
            t += int(parts[0])
            keys = int(parts[3])
        except ValueError:
            continue
        new = keys & ~prev
        for bit in (BIT_M1, BIT_M2, BIT_K1, BIT_K2):
            if new & bit:
                presses.append((t, bit))
        prev = keys

    return Replay(mode=mode, player=player, beatmap_md5=beatmap_md5, presses=presses)


# ---------------------------------------------------------------------------
# .osu beatmap parsing
# ---------------------------------------------------------------------------


@dataclass
class BeatmapFile:
    path: Path
    text: str
    meta: dict[str, str]
    audio_filename: str
    mode: int
    timing: list[tuple[float, float]]  # (offset, beat length) of uninherited points

    @property
    def title_unicode(self) -> str:
        return self.meta.get("TitleUnicode") or self.meta.get("Title", "")

    @property
    def title(self) -> str:
        return self.meta.get("Title", "")

    @property
    def artist_unicode(self) -> str:
        return self.meta.get("ArtistUnicode") or self.meta.get("Artist", "")

    @property
    def artist(self) -> str:
        return self.meta.get("Artist", "")

    @property
    def creator(self) -> str:
        return self.meta.get("Creator", "")

    @property
    def version(self) -> str:
        return self.meta.get("Version", "")

    @property
    def is_taiko(self) -> bool:
        return self.mode == 1 or "Mode: 1" in self.text


def parse_beatmap(path: Path) -> BeatmapFile:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    meta: dict[str, str] = {}
    audio = ""
    mode = 0
    timing: list[tuple[float, float]] = []
    section = ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line
            continue
        if not line or line.startswith("//"):
            continue
        if section == "[Metadata]" and ":" in line:
            key, value = line.split(":", 1)
            meta[key.strip()] = value.strip()
        elif section == "[General]":
            if line.startswith("AudioFilename:"):
                audio = line.split(":", 1)[1].strip()
            elif line.startswith("Mode:"):
                mode = int(line.split(":", 1)[1].strip() or 0)
        elif section == "[TimingPoints]":
            parts = line.split(",")
            if len(parts) >= 2:
                try:
                    offset, beat = float(parts[0]), float(parts[1])
                except ValueError:
                    continue
                if beat > 0:
                    timing.append((offset, beat))
    if not timing:
        raise ValueError(f"no uninherited timing points in {path}")
    return BeatmapFile(path, text, meta, audio, mode, timing)


# ---------------------------------------------------------------------------
# finding the beatmap + audio in the lazer file store
# ---------------------------------------------------------------------------


def iter_file_store(files_dir: Path):
    if not files_dir.is_dir():
        return
    for dirpath, _dirnames, filenames in os.walk(files_dir):
        for name in filenames:
            p = Path(dirpath) / name
            if p.is_file():
                yield p


def find_beatmap_by_md5(files_dir: Path, md5: str) -> Path | None:
    """Find the .osu file in lazer's content-addressed store whose MD5 matches."""
    for p in iter_file_store(files_dir):
        try:
            head = p.open("rb").read(64)
        except OSError:
            continue
        if b"osu file format" not in head:
            continue
        data = p.read_bytes()
        if hashlib.md5(data).hexdigest() == md5:
            return p
        if data.startswith(b"\xef\xbb\xbf") and hashlib.md5(data[3:]).hexdigest() == md5:
            return p
    return None


def find_beatmap_in_songs(songs_dir: Path, md5: str) -> Path | None:
    for p in songs_dir.rglob("*.osu"):
        try:
            data = p.read_bytes()
        except OSError:
            continue
        if hashlib.md5(data).hexdigest() == md5:
            return p
    return None


ID3_TEXT_ENCODINGS = {
    0: ("latin-1", "cp1251"),
    1: ("utf-16",),
    2: ("utf-16-be",),
    3: ("utf-8",),
}


def read_id3_tag(path: Path) -> bytes | None:
    """Read the full ID3v2 tag (album art can make it big)."""
    try:
        with path.open("rb") as f:
            header = f.read(10)
            if len(header) < 10 or header[:3] != b"ID3":
                return None
            size = (header[6] & 0x7F) << 21 | (header[7] & 0x7F) << 14 | (header[8] & 0x7F) << 7 | (header[9] & 0x7F)
            return header + f.read(size)
    except OSError:
        return None


def read_id3_text_fields(data: bytes) -> dict[str, list[str]]:
    """Very small ID3v2 reader returning text frames as raw candidate strings."""
    out: dict[str, list[str]] = defaultdict(list)
    if data[:3] != b"ID3" or len(data) < 10:
        return out
    size = (data[6] & 0x7F) << 21 | (data[7] & 0x7F) << 14 | (data[8] & 0x7F) << 7 | (data[9] & 0x7F)
    body = data[10:10 + size]
    pos = 0
    while pos + 10 <= len(body):
        frame_id = body[pos:pos + 4]
        if not frame_id.strip(b"\x00"):
            break
        try:
            frame_size = struct.unpack(">I", body[pos + 4:pos + 8])[0]
        except struct.error:
            break
        content = body[pos + 10:pos + 10 + frame_size]
        pos += 10 + frame_size
        if not content or not frame_id.startswith(b"T"):
            continue
        enc = content[0]
        raw = content[1:]
        for encoding in ID3_TEXT_ENCODINGS.get(enc, ("latin-1",)):
            try:
                text = raw.decode(encoding, "replace").strip("\x00 ")
            except Exception:
                continue
            if text:
                out[frame_id.decode("latin-1")].append(text)
    return out


def _normalise(value: str) -> str:
    value = value.lower()
    value = re.sub(r"[\W_]+", " ", value)
    return " ".join(value.split())


_MP3_BITRATES = {
    (1, 3): [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],
    (1, 2): [0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384],
    (1, 1): [0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448],
    (2, 3): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
    (2, 2): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
    (2, 1): [0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256],
}
_MP3_SAMPLERATES = {1: [44100, 48000, 32000], 2: [22050, 24000, 16000], 25: [11025, 12000, 8000]}


def mp3_duration(data: bytes) -> float:
    """Approximate duration in seconds by walking MPEG frames."""
    pos = 0
    if data[:3] == b"ID3":
        pos = 10 + ((data[6] & 0x7F) << 21 | (data[7] & 0x7F) << 14 | (data[8] & 0x7F) << 7 | (data[9] & 0x7F))
    total = 0.0
    while pos + 4 <= len(data):
        if data[pos] != 0xFF or (data[pos + 1] & 0xE0) != 0xE0:
            pos += 1
            continue
        ver_bits = (data[pos + 1] >> 3) & 3
        layer_bits = (data[pos + 1] >> 1) & 3
        if ver_bits == 1 or layer_bits == 0:
            pos += 1
            continue
        version = {3: 1, 2: 2, 0: 25}[ver_bits]
        layer = 4 - layer_bits
        br_idx = (data[pos + 2] >> 4) & 0xF
        sr_idx = (data[pos + 2] >> 2) & 3
        padding = (data[pos + 2] >> 1) & 1
        if br_idx in (0, 15) or sr_idx == 3:
            pos += 1
            continue
        bitrate = _MP3_BITRATES[(1 if version == 1 else 2, layer)][br_idx] * 1000
        samplerate = _MP3_SAMPLERATES[version][sr_idx]
        if layer == 3:
            spf = 1152 if version == 1 else 576
            flen = int(spf / 8 * bitrate / samplerate) + padding
        elif layer == 2:
            spf = 1152
            flen = int(144 * bitrate / samplerate) + padding
        else:
            spf = 384
            flen = int(12 * bitrate / samplerate + padding) * 4
        if flen <= 0:
            pos += 1
            continue
        total += spf / samplerate
        pos += flen
    return total


def _matches(a: str, b: str) -> bool:
    a, b = _normalise(a), _normalise(b)
    if not a or not b:
        return False
    return a == b or a in b or b in a


def find_audio(files_dir: Path, beatmap: BeatmapFile, osu_mtime: float, min_duration: float = 0.0) -> Path:
    """Match the audio file in the store by ID3 artist/title tags.

    Raises when the match is ambiguous instead of silently picking a wrong song.
    """
    candidates: list[tuple[int, float, Path, float, list[str], list[str]]] = []
    for p in iter_file_store(files_dir):
        try:
            if p.stat().st_size < 200_000:
                continue
            data = p.read_bytes()
        except OSError:
            continue
        if not (data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0)):
            continue
        tags = read_id3_text_fields(data)
        artists = tags.get("TPE1", [])
        titles = tags.get("TIT2", [])
        artist_ok = any(_matches(x, beatmap.artist) or _matches(x, beatmap.artist_unicode) for x in artists)
        title_ok = any(_matches(x, beatmap.title) or _matches(x, beatmap.title_unicode) for x in titles)
        score = (2 if artist_ok else 0) + (3 if title_ok else 0)
        if score == 0:
            continue
        duration = mp3_duration(data)
        if duration and duration < min_duration:
            continue
        try:
            delta = abs(p.stat().st_mtime - osu_mtime)
        except OSError:
            delta = float("inf")
        candidates.append((score, -delta, p, duration, artists, titles))

    if not candidates:
        raise FileNotFoundError("audio file not found. Pass --audio pointing at the song file.")

    candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)
    top_score = candidates[0][0]
    top = [c for c in candidates if c[0] == top_score]
    if top_score < 3 and len(top) > 1:
        listing = "\n".join(
            f"  duration {c[3]:.0f}s  {c[2]}  tags: {', '.join(c[4] + c[5]) or '(none)'}" for c in top
        )
        raise ValueError(
            "audio file is ambiguous (the osu! file store doesn't keep the link between .osu and audio).\n"
            "Pass --audio, or use the audio field in the GUI. Candidates:\n" + listing
        )
    return candidates[0][2]


# ---------------------------------------------------------------------------
# replay -> notes
# ---------------------------------------------------------------------------


def snap_time(time_ms: float, timing: list[tuple[float, float]], divisor: int) -> float:
    active = timing[0]
    for point in timing:
        if point[0] <= time_ms:
            active = point
        else:
            break
    offset, beat = active
    tick = beat / divisor
    return offset + round((time_ms - offset) / tick) * tick


def presses_to_notes(presses: list[tuple[int, int]], timing: list[tuple[float, float]], divisor: int):
    groups: dict[float, list[int]] = defaultdict(list)
    for time_ms, bit in presses:
        groups[round(snap_time(time_ms, timing, divisor), 3)].append(bit)

    notes = []
    for start, bits in sorted(groups.items()):
        don = sum(1 for b in bits if b in DON_BITS)
        kat = sum(1 for b in bits if b in KAT_BITS)
        if don == kat:
            kind = DON if bits[0] in DON_BITS else KAT
        else:
            kind = DON if don > kat else KAT
        notes.append((start, kind))
    return notes


def build_draft(beatmap: BeatmapFile, notes: list[tuple[float, str]], version_suffix: str = "Live Draft") -> str:
    objects = []
    for start, kind in notes:
        hitsound = 0 if kind == DON else 8  # 8 = clap, common kat hitsound
        objects.append(f"256,192,{start:.3f},1,{hitsound},0:0:0:0:")

    out: list[str] = []
    in_objects = False
    for line in beatmap.text.splitlines():
        if line.startswith("[HitObjects]"):
            in_objects = True
            out.append(line)
            out.extend(objects)
            continue
        if in_objects:
            continue
        if line.startswith("Version:"):
            out.append(f"Version: {beatmap.version} ({version_suffix})")
            continue
        if line.startswith("2,") and line.count(",") == 2:
            continue  # drop break periods, they get in the way of a full-song draft
        out.append(line)
    if not any(line.startswith("[HitObjects]") for line in out):
        out.append("[HitObjects]")
        out.extend(objects)
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# conversion driver
# ---------------------------------------------------------------------------


@dataclass
class ConvertResult:
    replay: Path
    osz: Path
    notes: int
    don: int
    kat: int
    beatmap: str
    audio: Path


def _safe_filename(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip(" .")


def convert_replay(
    replay_path: Path,
    lazer_dir: Path,
    out_dir: Path,
    divisor: int = 4,
    songs_dir: Path | None = None,
    audio_override: Path | None = None,
    open_after: bool = False,
) -> ConvertResult:
    replay = parse_replay(replay_path)
    if not replay.is_taiko:
        raise ValueError("only osu!taiko replays are supported for now")

    files_dir = lazer_dir / "files"
    osu_path = find_beatmap_by_md5(files_dir, replay.beatmap_md5)
    if osu_path is None and songs_dir is not None:
        osu_path = find_beatmap_in_songs(songs_dir, replay.beatmap_md5)
    if osu_path is None:
        raise FileNotFoundError(
            "beatmap not found in the osu! file store. "
            "Pass --songs-dir pointing at your osu! Songs folder, or import the map first."
        )

    beatmap = parse_beatmap(osu_path)
    if replay.presses == []:
        raise ValueError("replay contains no key presses")

    # audio
    audio: Path | None = audio_override
    if audio is None:
        local = osu_path.parent / beatmap.audio_filename
        if local.is_file():
            audio = local
    if audio is None:
        last_object = 0.0
        section = ""
        for line in beatmap.text.splitlines():
            line = line.strip()
            if line.startswith("["):
                section = line
            elif section == "[HitObjects]" and line:
                try:
                    last_object = max(last_object, float(line.split(",")[2]))
                except (IndexError, ValueError):
                    pass
        audio = find_audio(
            files_dir, beatmap, osu_path.stat().st_mtime,
            min_duration=max(0.0, last_object / 1000 - 1),
        )

    notes = presses_to_notes(replay.presses, beatmap.timing, divisor)
    draft = build_draft(beatmap, notes)

    out_dir.mkdir(parents=True, exist_ok=True)
    base = _safe_filename(
        f"{beatmap.artist} - {beatmap.title} ({beatmap.creator}) [{beatmap.version} (1/{divisor} Live Draft)]"
    )
    osu_out = out_dir / f"{base}.osu"
    osu_out.write_text(draft, encoding="utf-8", newline="\n")
    osz_out = out_dir / f"{base}.osz"
    with zipfile.ZipFile(osz_out, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(audio, beatmap.audio_filename or "audio.mp3")
        z.write(osu_out, osu_out.name)
    osu_out.unlink(missing_ok=True)

    if open_after:
        open_path(osz_out)

    return ConvertResult(
        replay=replay_path,
        osz=osz_out,
        notes=len(notes),
        don=sum(1 for _, k in notes if k == DON),
        kat=sum(1 for _, k in notes if k == KAT),
        beatmap=f"{beatmap.artist} - {beatmap.title} [{beatmap.version}]",
        audio=audio,
    )


def open_path(path: Path) -> None:
    if sys.platform == "win32":
        os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


# ---------------------------------------------------------------------------
# watcher
# ---------------------------------------------------------------------------


def watch(
    exports_dir: Path,
    lazer_dir: Path,
    out_dir: Path,
    divisor: int,
    open_after: bool,
    songs_dir: Path | None,
    on_result=None,
    on_error=None,
    stop: threading.Event | None = None,
) -> None:
    seen: set[tuple[str, float]] = set()
    for p in exports_dir.glob("*.osr"):
        seen.add((p.name, p.stat().st_mtime))
    print(f"watching {exports_dir} ...")
    while stop is None or not stop.is_set():
        for p in sorted(exports_dir.glob("*.osr")):
            try:
                key = (p.name, p.stat().st_mtime)
            except OSError:
                continue
            if key in seen:
                continue
            seen.add(key)
            time.sleep(0.5)  # let osu! finish writing
            try:
                result = convert_replay(p, lazer_dir, out_dir, divisor, songs_dir, open_after=open_after)
                msg = f"{result.beatmap}: {result.notes} notes ({result.don} don / {result.kat} kat) -> {result.osz.name}"
                print(msg)
                if on_result:
                    on_result(msg)
            except Exception as exc:  # noqa: BLE001 - keep watching
                msg = f"failed to convert {p.name}: {exc}"
                print(msg)
                if on_error:
                    on_error(msg)
        if stop is not None:
            stop.wait(2)
        else:
            time.sleep(2)


# ---------------------------------------------------------------------------
# autostart (Windows)
# ---------------------------------------------------------------------------


def autostart_command(watch_args: str) -> Path:
    return startup_dir() / "osu-live-draft.cmd"


def autostart_enabled() -> bool:
    return autostart_command("").is_file()


def set_autostart(enabled: bool, watch_args: str = "--watch") -> Path | None:
    if sys.platform != "win32":
        raise RuntimeError("autostart is only implemented for Windows")
    cmd = autostart_command(watch_args)
    if enabled:
        python = sys.executable
        pythonw = str(Path(python).with_name("pythonw.exe"))
        exe = pythonw if Path(pythonw).is_file() else python
        log = Path(os.environ.get("TEMP", Path.home())) / "osu-live-draft.log"
        cmd.parent.mkdir(parents=True, exist_ok=True)
        cmd.write_text(
            "@echo off\r\n"
            f'"{exe}" "{script_path()}" {watch_args} >> "{log}" 2>&1\r\n',
            encoding="utf-8",
        )
        return cmd
    cmd.unlink(missing_ok=True)
    return None


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------


def run_gui(lazer_dir: Path, out_dir: Path) -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    stop = threading.Event()
    watcher: threading.Thread | None = None

    root = tk.Tk()
    root.title(APP_NAME)
    root.geometry("760x480")

    lazer_var = tk.StringVar(value=str(lazer_dir))
    out_var = tk.StringVar(value=str(out_dir))
    divisor_var = tk.StringVar(value="4")
    watch_var = tk.BooleanVar(value=False)
    open_var = tk.BooleanVar(value=False)
    audio_var = tk.StringVar(value="")
    autostart_var = tk.BooleanVar(value=autostart_enabled())

    top = ttk.Frame(root, padding=10)
    top.pack(fill="x")

    ttk.Label(top, text="Данные osu!(lazer):").grid(row=0, column=0, sticky="w")
    ttk.Entry(top, textvariable=lazer_var, width=60).grid(row=0, column=1, padx=4)
    ttk.Button(top, text="...", width=3, command=lambda: lazer_var.set(filedialog.askdirectory() or lazer_var.get())).grid(row=0, column=2)

    ttk.Label(top, text="Куда сохранять:").grid(row=1, column=0, sticky="w", pady=4)
    ttk.Entry(top, textvariable=out_var, width=60).grid(row=1, column=1, padx=4)
    ttk.Button(top, text="...", width=3, command=lambda: out_var.set(filedialog.askdirectory() or out_var.get())).grid(row=1, column=2)

    ttk.Label(top, text="Аудио (если подставилось не то):").grid(row=2, column=0, sticky="w", pady=4)
    ttk.Entry(top, textvariable=audio_var, width=60).grid(row=2, column=1, padx=4)
    ttk.Button(top, text="...", width=3, command=lambda: audio_var.set(filedialog.askopenfilename(filetypes=[("Audio", "*.mp3 *.ogg *.wav"), ("All files", "*.*")]) or audio_var.get())).grid(row=2, column=2)

    opts = ttk.Frame(root, padding=(10, 0))
    opts.pack(fill="x")
    ttk.Label(opts, text="Beat snap divisor:").pack(side="left")
    ttk.Combobox(opts, textvariable=divisor_var, values=["2", "3", "4", "6", "8"], width=4).pack(side="left", padx=4)
    ttk.Checkbutton(opts, text="Следить за экспортом (F2 в osu!)", variable=watch_var, command=lambda: toggle_watch()).pack(side="left", padx=12)
    ttk.Checkbutton(opts, text="Открывать .osz после конвертации", variable=open_var).pack(side="left")
    ttk.Checkbutton(opts, text="Автозапуск с Windows", variable=autostart_var, command=lambda: toggle_autostart(autostart_var.get())).pack(side="left", padx=12)

    buttons = ttk.Frame(root, padding=10)
    buttons.pack(fill="x")
    ttk.Button(buttons, text="Конвертировать последний реплей", command=lambda: convert_latest()).pack(side="left")
    ttk.Button(buttons, text="Открыть папку", command=lambda: open_path(Path(out_var.get()))).pack(side="left", padx=6)

    log = tk.Text(root, height=16, wrap="word", state="disabled")
    log.pack(fill="both", expand=True, padx=10, pady=(0, 10))

    def write_log(msg: str):
        def apply():
            log.configure(state="normal")
            log.insert("end", msg + "\n")
            log.see("end")
            log.configure(state="disabled")
        root.after(0, apply)

    def exports_dir() -> Path:
        return Path(lazer_var.get()) / "exports"

    def latest_replay() -> Path | None:
        files = sorted(exports_dir().glob("*.osr"), key=lambda p: p.stat().st_mtime, reverse=True)
        return files[0] if files else None

    def convert_latest():
        replay = latest_replay()
        if replay is None:
            messagebox.showinfo(APP_NAME, "В папке exports нет .osr. Сыграй карту и нажми F2 на экране результатов.")
            return
        try:
            result = convert_replay(
                replay, Path(lazer_var.get()), Path(out_var.get()),
                int(divisor_var.get()), open_after=open_var.get(),
                audio_override=Path(audio_var.get()) if audio_var.get() else None,
            )
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(APP_NAME, str(exc))
            return
        write_log(f"{result.beatmap}: {result.notes} notes ({result.don} don / {result.kat} kat) -> {result.osz}")
        write_log(f"audio: {result.audio}")

    def toggle_watch():
        nonlocal watcher
        if watch_var.get():
            stop.clear()
            watcher = threading.Thread(target=watch_loop, daemon=True)
            watcher.start()
            write_log("Слежение включено.")
        else:
            stop.set()
            write_log("Слежение выключено.")

    def watch_loop():
        watch(
            exports_dir(), Path(lazer_var.get()), Path(out_var.get()),
            int(divisor_var.get()), open_var.get(), None,
            on_result=write_log, on_error=write_log, stop=stop,
        )

    def toggle_autostart(enabled: bool):
        try:
            set_autostart(enabled, "--watch")
        except Exception as exc:  # noqa: BLE001
            autostart_var.set(autostart_enabled())
            messagebox.showerror(APP_NAME, str(exc))

    def on_close():
        stop.set()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="live_draft", description="Turn osu! taiko replays into beatmap drafts.")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {VERSION}")
    parser.add_argument("--lazer-dir", type=Path, default=default_lazer_dir(), help="osu!(lazer) data folder")
    parser.add_argument("--out-dir", type=Path, default=default_output_dir(), help="where .osz drafts are written")
    parser.add_argument("--divisor", type=int, default=4, choices=[2, 3, 4, 6, 8], help="beat snap divisor (default 4)")
    parser.add_argument("--songs-dir", type=Path, help="osu!(stable) Songs folder as a beatmap fallback")
    parser.add_argument("--audio", type=Path, help="explicit audio file if auto-detection fails")
    parser.add_argument("--open", dest="open_after", action="store_true", help="open the .osz after conversion")
    parser.add_argument("--replay", type=Path, help="convert one .osr and exit")
    parser.add_argument("--watch", action="store_true", help="watch the exports folder and convert new replays")
    parser.add_argument("--gui", action="store_true", help="launch the small GUI")

    args = parser.parse_args(argv)

    if args.gui:
        run_gui(args.lazer_dir, args.out_dir)
        return 0

    if args.replay:
        result = convert_replay(
            args.replay, args.lazer_dir, args.out_dir, args.divisor,
            songs_dir=args.songs_dir, audio_override=args.audio, open_after=args.open_after,
        )
        print(f"{result.beatmap}: {result.notes} notes ({result.don} don / {result.kat} kat)")
        print(f"audio: {result.audio}")
        print(f"-> {result.osz}")
        return 0

    if args.watch:
        try:
            watch(args.lazer_dir / "exports", args.lazer_dir, args.out_dir, args.divisor,
                  args.open_after, args.songs_dir)
        except KeyboardInterrupt:
            pass
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
