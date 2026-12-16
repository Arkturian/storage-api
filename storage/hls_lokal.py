"""HLS from a video with ffmpeg inside the storage worker (#7000).

Customer instances have no transcoding-api (the core's own service on :8082),
and the "local" mode of the arkturian-transcoding package writes one MP4 per
rendition, never a master.m3u8, so no stream ever came of it there. This module
is the "lokal" mode: ffprobe reads the source, ffmpeg writes one HLS rendition
per step that the source can fill, the master playlist is written last, and the
finished set replaces the target folder in one rename. A failed run leaves the
previous stream as it was.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

SEGMENT_SEKUNDEN = 6
# (name, short edge, video bit rate): the core's ladder without 4k.
STUFEN = (("1080p", 1080, 5_000_000), ("720p", 720, 2_800_000), ("480p", 480, 1_200_000))
KLEINSTE_RATE = 800_000
AUDIO_RATE = 128_000
_UNBEKANNT = {None, "", "unknown", "reserved", "unspecified"}


class HlsFehler(Exception):
    """The video could not be turned into a stream; the message says why."""


@dataclass(frozen=True)
class Quelle:
    breite: int
    hoehe: int
    dauer: float
    ton: bool
    farbe: tuple  # (primaries, transfer, matrix), each None when unknown


@dataclass(frozen=True)
class Stufe:
    name: str
    kante: int
    rate: int


def werkzeuge_fehlen() -> Optional[str]:
    """Why this mode cannot run here, or None."""
    for prog in ("ffmpeg", "ffprobe"):
        if shutil.which(prog) is None:
            return f"{prog} is not installed"
    return None


def pruefen(pfad: Path, zeitlimit: int = 60) -> Quelle:
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format",
                            str(pfad)], capture_output=True, text=True, timeout=zeitlimit, check=False)
    except subprocess.TimeoutExpired:
        raise HlsFehler("ffprobe took too long")
    if r.returncode != 0:
        raise HlsFehler(f"ffprobe could not read the video: {r.stderr.strip()[-300:]}")
    daten = json.loads(r.stdout or "{}")
    streams = daten.get("streams") or []
    bild = next((s for s in streams if s.get("codec_type") == "video"), None)
    if bild is None or not bild.get("width") or not bild.get("height"):
        raise HlsFehler("no video stream")
    try:
        dauer = float((daten.get("format") or {}).get("duration") or bild.get("duration") or 0)
    except ValueError:
        dauer = 0.0
    farbe = tuple(None if bild.get(k) in _UNBEKANNT else bild.get(k)
                  for k in ("color_primaries", "color_transfer", "color_space"))
    return Quelle(int(bild["width"]), int(bild["height"]), dauer,
                  any(s.get("codec_type") == "audio" for s in streams), farbe)


def stufen_fuer(q: Quelle) -> List[Stufe]:
    """Every step the source fills; a smaller source gets one step at its own size."""
    kurz = min(q.breite, q.hoehe)
    gewaehlt = [Stufe(n, k, r) for n, k, r in STUFEN if k <= kurz]
    return gewaehlt or [Stufe("original", kurz - kurz % 2, KLEINSTE_RATE)]


def _skalieren(q: Quelle, s: Stufe) -> str:
    # The short edge gets the step's size; -2 keeps the aspect ratio with an even edge.
    return f"scale=-2:{s.kante}" if q.breite >= q.hoehe else f"scale={s.kante}:-2"


def _farbe(q: Quelle) -> List[str]:
    args = []
    for flag, wert in zip(("-color_primaries", "-color_trc", "-colorspace"), q.farbe):
        if wert:
            args += [flag, wert]
    return args


def _befehl(quelle: Path, ordner: Path, q: Quelle, s: Stufe) -> List[str]:
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(quelle), "-map", "0:v:0"]
    if q.ton:
        cmd += ["-map", "0:a:0"]
    cmd += ["-vf", f"{_skalieren(q, s)},format=yuv420p",
            "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high", "-crf", "21",
            "-maxrate", str(s.rate), "-bufsize", str(2 * s.rate),
            "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_SEKUNDEN})", *_farbe(q)]
    if q.ton:
        cmd += ["-c:a", "aac", "-b:a", str(AUDIO_RATE), "-ar", "48000", "-ac", "2"]
    cmd += ["-f", "hls", "-hls_time", str(SEGMENT_SEKUNDEN), "-hls_playlist_type", "vod",
            "-hls_flags", "independent_segments",
            "-hls_segment_filename", str(ordner / f"{s.name}_%03d.ts"), str(ordner / f"{s.name}.m3u8")]
    return cmd


def _groesse(segment: Path) -> str:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                        "-of", "csv=p=0:s=x", str(segment)], capture_output=True, text=True, timeout=60)
    groesse = (r.stdout or "").strip().splitlines()
    if r.returncode != 0 or not groesse:
        raise HlsFehler(f"rendition {segment.stem} has no readable segment")
    return groesse[0]


def umwandeln(quelle: Path, ziel: Path, max_sekunden: int) -> List[str]:
    """Write the HLS set of `quelle` to `ziel`; returns the rendition names.

    Raises HlsFehler with the reason. `ziel` changes only on success."""
    q = pruefen(quelle)
    if q.dauer > max_sekunden:
        raise HlsFehler(f"video is {q.dauer:.0f} s long, this instance converts at most {max_sekunden} s")
    stufen = stufen_fuer(q)
    ziel.parent.mkdir(parents=True, exist_ok=True)
    arbeit = ziel.parent / f".tmp-{ziel.name}-{secrets.token_hex(4)}"
    arbeit.mkdir()
    try:
        zeitlimit = max(600, int(q.dauer * 20))
        master = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-INDEPENDENT-SEGMENTS"]
        for s in stufen:
            try:
                r = subprocess.run(_befehl(quelle, arbeit, q, s), capture_output=True, text=True,
                                   timeout=zeitlimit, check=False)
            except subprocess.TimeoutExpired:
                raise HlsFehler(f"ffmpeg took longer than {zeitlimit} s for {s.name}")
            if r.returncode != 0:
                raise HlsFehler(f"ffmpeg failed for {s.name}: {r.stderr.strip()[-300:]}")
            erstes = arbeit / f"{s.name}_000.ts"
            master += [f"#EXT-X-STREAM-INF:BANDWIDTH={s.rate + (AUDIO_RATE if q.ton else 0)},"
                       f"RESOLUTION={_groesse(erstes)}", f"{s.name}.m3u8"]
        (arbeit / "master.m3u8").write_text("\n".join(master) + "\n", encoding="utf-8")
        alt = None
        if ziel.exists():
            alt = ziel.parent / f".alt-{ziel.name}-{secrets.token_hex(4)}"
            os.rename(ziel, alt)
        try:
            os.rename(arbeit, ziel)
        except OSError:
            if alt is not None:
                os.rename(alt, ziel)  # the previous stream goes back where it was
            raise
        if alt is not None:
            shutil.rmtree(alt)
        return [s.name for s in stufen]
    finally:
        if arbeit.exists():
            shutil.rmtree(arbeit)
