"""FFmpeg-subprocess fallback extraction backend.

Used only when PyAV (``av``) is not importable. It relies on an ``ffmpeg`` /
``ffprobe`` binary being available on the system and copies the subtitle track
verbatim (``-c:s copy``) instead of transcoding it to SRT, preserving the
source format.
"""

from __future__ import annotations

import json
import subprocess
from subprocess import TimeoutExpired as _TimeoutExpired

from . import (
    AudioTrack,
    ExtractionError,
    SubtitleTrack,
)


def _safe_ffmpeg_path(path: str) -> str:
    """Guard relative paths starting with '-' so ffmpeg/ffprobe won't parse them as flags."""
    if path.startswith("-"):
        return f"./{path}"
    return path


def _probe(path: str, codec_type: str = "subtitle") -> list:
    safe_path = _safe_ffmpeg_path(path)
    try:
        out = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=index,codec_name,codec_type,language:stream_tags=language,title",
                "-of",
                "json",
                safe_path,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
    except FileNotFoundError as exc:
        raise ExtractionError("ffprobe not found") from exc
    except _TimeoutExpired as exc:
        raise ExtractionError("ffprobe timed out") from exc

    if out.returncode != 0:
        raise ExtractionError(out.stderr.decode("utf-8", "ignore"))

    data = json.loads(out.stdout.decode("utf-8", "ignore"))
    tracks = []
    for stream in data.get("streams", []):
        if stream.get("codec_type") != codec_type:
            continue
        codec = stream.get("codec_name", "")
        family = {
            "ass": "ass",
            "ssa": "ssa",
            "subrip": "srt",
            "srt": "srt",
            "mov_text": "srt",
            "tx3g": "srt",
            "text": "srt",
            "webvtt": "vtt",
        }.get(codec.lower())
        if codec_type == "subtitle" and not family:
            continue
        tags = stream.get("tags", {}) or {}
        if codec_type == "subtitle":
            tracks.append(
                SubtitleTrack(
                    index=int(stream["index"]),
                    codec=codec,
                    codec_family=family,
                    language=tags.get("language"),
                    title=tags.get("title"),
                )
            )
        else:
            tracks.append(
                AudioTrack(
                    index=int(stream["index"]),
                    codec=codec,
                    language=tags.get("language"),
                    title=tags.get("title"),
                )
            )
    return tracks


def list_subtitle_tracks(path: str) -> list:
    return _probe(path)


def list_audio_streams(path: str) -> list:
    return _probe(path, codec_type="audio")


def extract_track(path: str, track_index: int, out_path: str) -> str:
    tracks = _probe(path)
    match = next((t for t in tracks if t.index == track_index), None)
    if match is None:
        raise ExtractionError(f"No subtitle track with index {track_index}")
    family = match.codec_family

    codec_lower = (match.codec or "").lower()
    if codec_lower in ("mov_text", "tx3g"):
        if out_path.lower().endswith(".vtt") or family == "vtt":
            sub_codec = "webvtt"
            out_family = "vtt"
        else:
            sub_codec = "srt"
            out_family = "srt"
    elif codec_lower == "webvtt" and out_path.lower().endswith(".srt"):
        sub_codec = "srt"
        out_family = "srt"
    else:
        sub_codec = "copy"
        out_family = family

    cmd = [
        "ffmpeg",
        "-i",
        _safe_ffmpeg_path(path),
        "-map",
        f"0:{track_index}",
        "-c:s",
        sub_codec,
        "-y",
        _safe_ffmpeg_path(out_path),
    ]
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )
    except FileNotFoundError as exc:
        raise ExtractionError("ffmpeg not found") from exc
    except _TimeoutExpired as exc:
        raise ExtractionError("ffmpeg timed out") from exc

    if result.returncode != 0:
        raise ExtractionError(result.stderr.decode("utf-8", "ignore"))
    return out_family
