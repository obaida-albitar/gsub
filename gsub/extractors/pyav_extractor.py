"""PyAV (``av``) based subtitle extraction backend.

PyAV wraps FFmpeg's libraries and ships them inside its wheel, so no system
FFmpeg binary is required. For ASS/SSA tracks we reconstruct a valid ``.ass`` /
``.ssa`` file from the stream's ``CodecPrivate`` (the ``[Script Info]``,
``[V4+ Styles]`` and ``[Events]`` header, which may already contain static
``Comment:`` lines) followed by the timed ``Dialogue:`` lines taken from each
packet. Start/End timestamps are derived from the packet's presentation
timestamp and duration because the packet payload only carries the remaining
event fields. This matches the output of ``mkvextract``.

For text based tracks (SubRip, MOV text, ...) we rebuild an SRT file from the
packet timestamps and payload.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Optional

import av

from gsub.parsers.encoding import decode_subtitle_text

from . import (
    AudioTrack,
    ExtractionError,
    SubtitleTrack,
    UnsupportedSubtitleCodec,
)


def _resolve_family(stream) -> str:
    """Determine the output family for a PyAV subtitle stream.

    PyAV reports both ASS (``S_TEXT/ASS``) and SSA (``S_TEXT/SSA``) tracks as
    codec name ``"ssa"``. To pick the correct ``.ass`` vs ``.ssa`` extension we
    inspect the stream's ``CodecPrivate``: a ``[V4+ Styles]`` section means the
    track is true ASS (v4+), otherwise it is SSA v4.
    """
    name = (stream.codec_context.name or "").lower()
    if name == "webvtt":
        return "vtt"
    if name in ("subrip", "srt", "text", "mov_text", "tx3g"):
        return "srt"
    if name in ("ass", "ssa"):
        extra = stream.codec_context.extradata or b""
        if b"[V4+ Styles]" in extra:
            return "ass"
        if b"[V4 Styles]" in extra:
            return "ssa"
        # Fall back to the codec name when the header is absent.
        return "ass" if name == "ass" else "ssa"
    raise UnsupportedSubtitleCodec(
        f"Unsupported subtitle codec: {stream.codec_context.name}"
    )


def list_subtitle_tracks(path: str) -> list:
    container = av.open(path)
    try:
        tracks = []
        for stream in container.streams:
            if stream.type != "subtitle":
                continue
            try:
                family = _resolve_family(stream)
            except UnsupportedSubtitleCodec:
                continue
            tracks.append(
                SubtitleTrack(
                    index=stream.index,
                    codec=stream.codec_context.name,
                    codec_family=family,
                    language=stream.language,
                    title=getattr(stream, "title", None),
                )
            )
        return tracks
    finally:
        container.close()


def list_audio_streams(path: str) -> list:
    """List the audio streams of *path* in container order.

    The stream ``index`` is the container-level index used to address the
    stream when decoding (e.g. the waveform peak extraction).
    """
    container = av.open(path)
    try:
        tracks = []
        for stream in container.streams:
            if stream.type != "audio":
                continue
            tracks.append(
                AudioTrack(
                    index=stream.index,
                    codec=stream.codec_context.name,
                    language=stream.language,
                    title=getattr(stream, "title", None),
                )
            )
        return tracks
    finally:
        container.close()


def _fmt_ass_time(seconds: Optional[Fraction | float]) -> str:
    """Format a duration in seconds as ``H:MM:SS.cc`` (centiseconds)."""
    if seconds is None:
        return "0:00:00.00"
    cs_total = int(round(max(0.0, float(seconds)) * 100))
    hours, rem = divmod(cs_total, 360000)
    minutes, rem = divmod(rem, 6000)
    secs, cs = divmod(rem, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def _split_ms(seconds: Optional[Fraction | float]) -> tuple[int, int, int, int]:
    if seconds is None:
        return 0, 0, 0, 0
    ms_total = int(round(max(0.0, float(seconds)) * 1000))
    hours, rem = divmod(ms_total, 3600000)
    minutes, rem = divmod(rem, 60000)
    secs, ms = divmod(rem, 1000)
    return hours, minutes, secs, ms


def _fmt_srt_time(seconds: Optional[Fraction | float]) -> str:
    """Format a duration in seconds as ``HH:MM:SS,mmm`` (SRT style)."""
    hours, minutes, secs, ms = _split_ms(seconds)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def _fmt_vtt_time(seconds: Optional[Fraction | float]) -> str:
    """Format a duration in seconds as ``HH:MM:SS.mmm`` (WebVTT style)."""
    hours, minutes, secs, ms = _split_ms(seconds)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def _decode_mov_text_packet(data: bytes) -> str:
    """Decode an MP4 ``mov_text`` / ``tx3g`` packet payload.

    ISO-BMFF timed text packets start with a 2-byte big-endian text byte-length
    prefix followed by UTF-8 (or BOM-prefixed UTF-16) text and optional trailing
    modifier atoms (``styl``, ``hlit``, ``krok``, ``blnk``, ``twrp``, etc.).
    Falls back to decoding *data* directly when the 2-byte length prefix does
    not match the packet boundaries.
    """
    if not data:
        return ""
    if len(data) >= 2:
        text_len = int.from_bytes(data[:2], "big")
        if 2 + text_len <= len(data):
            payload = data[2 : 2 + text_len]
            if payload.startswith((b"\xfe\xff", b"\xff\xfe")):
                return payload.decode("utf-16", "replace").rstrip("\x00")
            return payload.decode("utf-8", "replace").rstrip("\x00")
    return data.decode("utf-8", "replace").rstrip("\x00")


def _reconstruct_ass_line(
    raw: str, pts: Optional[Fraction | float], duration: Optional[Fraction | float]
) -> str:
    """Build a ``Dialogue:`` or ``Comment:`` line from a raw ASS packet payload.

    The raw payload omits the ``Dialogue:``/``Comment:`` prefix and the
    Start/End timestamps, and prepends a Matroska read-order field. The event
    fields therefore are laid out as::

        ReadOrder, Layer, Style, Name, MarginL, MarginR, MarginV, Effect, Text
    """
    line = raw.strip()
    prefix = "Dialogue"
    if line.startswith("Comment:"):
        prefix = "Comment"
        line = line.split(":", 1)[1].strip()
    elif line.startswith("Dialogue:"):
        line = line.split(":", 1)[1].strip()

    parts = line.split(",")
    if len(parts) < 9:
        # Malformed/short payload: emit verbatim inside Dialogue/Comment line.
        return f"{prefix}: {line}"

    rest = parts[2:]  # drop ReadOrder and Layer
    layer = parts[1]
    style, name, margin_l, margin_r, margin_v, effect = rest[0:6]
    text = ",".join(rest[6:])

    start = _fmt_ass_time(pts)
    end_pts = (pts + duration) if (pts is not None and duration is not None) else pts
    end = _fmt_ass_time(end_pts)
    return (
        f"{prefix}: {layer},{start},{end},{style},{name},"
        f"{margin_l},{margin_r},{margin_v},{effect},{text}"
    )


def _write_ass(container, stream, out_path: str) -> None:
    time_base = stream.time_base or Fraction(1, 1000)
    extra = stream.codec_context.extradata
    if extra:
        header = decode_subtitle_text(bytes(extra))
    else:
        header = ""

    header = header.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
    if header and not header.endswith("\r\n"):
        header += "\r\n"

    if "[Events]" not in header:
        header += "\r\n[Events]\r\n"
        header += (
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, "
            "MarginV, Effect, Text\r\n"
        )

    lines = [header]
    for packet in container.demux(stream):
        data = bytes(packet)
        if not data:
            continue
        raw = data.decode("utf-8", "replace")
        pts = packet.pts * time_base if packet.pts is not None else None
        dur = packet.duration * time_base if packet.duration is not None else None
        lines.append(_reconstruct_ass_line(raw, pts, dur) + "\r\n")

    with open(out_path, "w", encoding="utf-8-sig", newline="") as fh:
        fh.write("".join(lines))


def _iter_text_cues(container, stream):
    time_base = stream.time_base or Fraction(1, 1000)
    codec_name = (stream.codec_context.name or "").lower()
    is_mov_text = codec_name in ("mov_text", "tx3g")
    for packet in container.demux(stream):
        data = bytes(packet)
        if not data:
            continue
        raw_text = (
            _decode_mov_text_packet(data)
            if is_mov_text
            else data.decode("utf-8", "replace")
        )
        text = raw_text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
        if not text:
            continue
        pts = packet.pts * time_base if packet.pts is not None else None
        end_pts = (
            (packet.pts + packet.duration) * time_base
            if packet.pts is not None and packet.duration is not None
            else pts
        )
        yield pts, end_pts, text


def _write_srt(container, stream, out_path: str) -> None:
    blocks = []
    for index, (pts, end_pts, text) in enumerate(_iter_text_cues(container, stream), start=1):
        start = _fmt_srt_time(pts)
        end = _fmt_srt_time(end_pts)
        blocks.append(f"{index}\n{start} --> {end}\n{text}\n")

    with open(out_path, "w", encoding="utf-8", newline="") as fh:
        fh.write("\n".join(blocks))


def _write_vtt(container, stream, out_path: str) -> None:
    blocks = []
    for pts, end_pts, text in _iter_text_cues(container, stream):
        start = _fmt_vtt_time(pts)
        end = _fmt_vtt_time(end_pts)
        blocks.append(f"{start} --> {end}\n{text}\n")

    content = "WEBVTT\n\n" + "\n".join(blocks) if blocks else "WEBVTT\n\n"
    with open(out_path, "w", encoding="utf-8", newline="") as fh:
        fh.write(content)


def extract_track(path: str, track_index: int, out_path: str) -> str:
    container = av.open(path)
    try:
        stream = None
        for s in container.streams:
            if s.type == "subtitle" and s.index == track_index:
                stream = s
                break
        if stream is None:
            raise ExtractionError(f"No subtitle track with index {track_index}")

        family = _resolve_family(stream)
        if family in ("ass", "ssa"):
            _write_ass(container, stream, out_path)
        elif family == "vtt":
            _write_vtt(container, stream, out_path)
        else:
            _write_srt(container, stream, out_path)
        return family
    finally:
        container.close()
