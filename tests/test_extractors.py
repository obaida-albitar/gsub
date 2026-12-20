"""Tests for the subtitle extraction backend."""

import os
import types
from fractions import Fraction

import pytest

av = pytest.importorskip("av")

from gsub.extractors import (
    EXTENSION_FOR_FORMAT,
    detect_format,
    extract_track_by_gst,
    list_subtitle_tracks,
)
from gsub.extractors.pyav_extractor import (
    _decode_mov_text_packet,
    _fmt_ass_time,
    _fmt_srt_time,
    _fmt_vtt_time,
    _reconstruct_ass_line,
    _resolve_family,
    extract_track as pyav_extract_track,
)

# Optional, user-provided fixtures used for fidelity comparison.
_ANIME_DIR = "/home/obaida/Anime/Undead Unluck Winter-hen"
TEST_MKV = os.path.join(
    _ANIME_DIR,
    "Undead.Unluck.S00E01v2.Winter.Arc.1080p.AMZN.WEB-DL.JPN.DDP2.0.H.264.ESub-ToonsHub.mkv",
)
REF_ASS = os.path.join(_ANIME_DIR, "mkvextract_subtitle.ass")


def test_fmt_ass_time():
    assert _fmt_ass_time(1.67) == "0:00:01.67"
    assert _fmt_ass_time(5.18) == "0:00:05.18"
    assert _fmt_ass_time(3661.5) == "1:01:01.50"
    assert _fmt_ass_time(59.996) == "0:01:00.00"
    assert _fmt_ass_time(59.999) == "0:01:00.00"
    assert _fmt_ass_time(-1.0) == "0:00:00.00"
    assert _fmt_ass_time(None) == "0:00:00.00"


def test_fmt_srt_time():
    assert _fmt_srt_time(1.0) == "00:00:01,000"
    assert _fmt_srt_time(3.5) == "00:00:03,500"
    assert _fmt_srt_time(59.9996) == "00:01:00,000"
    assert _fmt_srt_time(None) == "00:00:00,000"


def test_fmt_vtt_time():
    assert _fmt_vtt_time(1.0) == "00:00:01.000"
    assert _fmt_vtt_time(3661.5) == "01:01:01.500"
    assert _fmt_vtt_time(59.9996) == "00:01:00.000"
    assert _fmt_vtt_time(None) == "00:00:00.000"


def test_reconstruct_ass_line():
    raw = "0,0,Default,,0,0,0,,{\\an8}Hello\\NWorld"
    line = _reconstruct_ass_line(raw, 1.67, 3.51)
    assert line.startswith("Dialogue: 0,0:00:01.67,0:00:05.18,Default,,")
    assert line.endswith("{\\an8}Hello\\NWorld")


def test_reconstruct_ass_line_comment_and_none_duration():
    raw = "Comment: 1,0,Sign,,0,0,0,,Author note, with comma"
    line = _reconstruct_ass_line(raw, Fraction(5, 2), None)
    assert line == "Comment: 0,0:00:02.50,0:00:02.50,Sign,,0,0,0,,Author note, with comma"


def test_reconstruct_ass_line_short_payload():
    assert _reconstruct_ass_line("garbage", 0.0, 1.0) == "Dialogue: garbage"
    # 8 fields (< 9 required) must not raise and preserves Comment prefix.
    assert _reconstruct_ass_line("Comment: 0,0,S,,0,0,0,", 0.0, 1.0) == "Comment: 0,0,S,,0,0,0,"


def test_decode_mov_text_packet():
    # Length-prefixed UTF-8 payload + trailing 'styl' atom ignored.
    pkt = b"\x00\x05Hello" + b"\x00\x00\x00\x12styl\x00\x01\x00\x00\x00\x05"
    assert _decode_mov_text_packet(pkt) == "Hello"

    # UTF-16 BOM payload inside length-prefixed packet.
    utf16_text = "Hi".encode("utf-16")
    pkt_u16 = len(utf16_text).to_bytes(2, "big") + utf16_text + b"\x00\x00\x00\x08hlit"
    assert _decode_mov_text_packet(pkt_u16) == "Hi"

    # Plain-text fallback when length prefix does not fit packet length.
    assert _decode_mov_text_packet(b"Plain subtitle\x00") == "Plain subtitle"
    assert _decode_mov_text_packet(b"") == ""


def test_family():
    class _S:
        def __init__(self, name, extra=b""):
            self.codec_context = type("C", (), {"name": name, "extradata": extra})()

    assert _resolve_family(_S("ass", b"[V4+ Styles]")) == "ass"
    assert _resolve_family(_S("ssa", b"[V4+ Styles]")) == "ass"
    assert _resolve_family(_S("ssa", b"[V4 Styles]")) == "ssa"
    assert _resolve_family(_S("subrip")) == "srt"
    assert _resolve_family(_S("mov_text")) == "srt"
    assert _resolve_family(_S("tx3g")) == "srt"
    assert _resolve_family(_S("webvtt")) == "vtt"
    with pytest.raises(Exception):
        _resolve_family(_S("hdmv_pgs_subtitle"))


def test_extension_mapping():
    assert EXTENSION_FOR_FORMAT["ass"] == ".ass"
    assert EXTENSION_FOR_FORMAT["ssa"] == ".ssa"
    assert EXTENSION_FOR_FORMAT["srt"] == ".srt"
    assert EXTENSION_FOR_FORMAT["vtt"] == ".vtt"


class _FakePacket:
    def __init__(self, data: bytes, pts, duration):
        self._data = data
        self.pts = pts
        self.duration = duration

    def __bytes__(self):
        return self._data


class _FakeStream:
    def __init__(self, index, codec_name, extradata=b"", time_base=Fraction(1, 1000)):
        self.index = index
        self.type = "subtitle"
        self.time_base = time_base
        self.codec_context = types.SimpleNamespace(name=codec_name, extradata=extradata)


class _FakeContainer:
    def __init__(self, stream, packets):
        self.streams = [stream]
        self._packets = packets
        self.closed = False

    def demux(self, stream):
        return iter(self._packets)

    def close(self):
        self.closed = True


def test_extract_srt_null_duration_and_mov_text(monkeypatch, tmp_path):
    import gsub.extractors.pyav_extractor as pyav_mod

    stream = _FakeStream(0, "mov_text")
    packets = [
        _FakePacket(b"\x00\x05Hello\x00\x00\x00\x0cstyl\x00\x00", pts=2500, duration=None),
        _FakePacket(b"\x00\x05World", pts=4000, duration=1500),
    ]
    container = _FakeContainer(stream, packets)
    monkeypatch.setattr(pyav_mod.av, "open", lambda _p: container)

    out = tmp_path / "out.srt"
    fmt = pyav_extract_track("dummy.mp4", 0, str(out))
    assert fmt == "srt"
    assert container.closed
    content = out.read_text(encoding="utf-8")
    assert "1\n00:00:02,500 --> 00:00:02,500\nHello\n" in content
    assert "2\n00:00:04,000 --> 00:00:05,500\nWorld\n" in content


def test_extract_vtt_track(monkeypatch, tmp_path):
    import gsub.extractors.pyav_extractor as pyav_mod

    stream = _FakeStream(0, "webvtt")
    packets = [
        _FakePacket(b"Line one", pts=1000, duration=2000),
        _FakePacket(b"Line two", pts=5000, duration=None),
    ]
    container = _FakeContainer(stream, packets)
    monkeypatch.setattr(pyav_mod.av, "open", lambda _p: container)

    out = tmp_path / "out.vtt"
    fmt = pyav_extract_track("dummy.webm", 0, str(out))
    assert fmt == "vtt"
    content = out.read_text(encoding="utf-8")
    assert content.startswith("WEBVTT\n\n")
    assert "00:00:01.000 --> 00:00:03.000\nLine one\n" in content
    assert "00:00:05.000 --> 00:00:05.000\nLine two\n" in content


def test_extract_ass_preserves_comment_and_null_duration(monkeypatch, tmp_path):
    import gsub.extractors.pyav_extractor as pyav_mod

    stream = _FakeStream(0, "ass", extradata=b"[Script Info]\n[V4+ Styles]\n")
    packets = [
        _FakePacket(b"Comment: 0,0,Default,,0,0,0,,Note", pts=1000, duration=None),
        _FakePacket(b"1,0,Default,,0,0,0,,Spoken", pts=2000, duration=1500),
    ]
    container = _FakeContainer(stream, packets)
    monkeypatch.setattr(pyav_mod.av, "open", lambda _p: container)

    out = tmp_path / "out.ass"
    fmt = pyav_extract_track("dummy.mkv", 0, str(out))
    assert fmt == "ass"
    content = out.read_text(encoding="utf-8-sig")
    assert "Comment: 0,0:00:01.00,0:00:01.00,Default,,0,0,0,,Note" in content
    assert "Dialogue: 0,0:00:02.00,0:00:03.50,Default,,0,0,0,,Spoken" in content


def test_extract_ass_handles_legacy_non_utf8_extradata(monkeypatch, tmp_path):
    """Regression: non-UTF-8 ASS CodecPrivate extradata (e.g. Shift-JIS/CP1256) must decode cleanly."""
    import gsub.extractors.pyav_extractor as pyav_mod

    for enc, title in (
        ("shift_jis", "こんにちは世界、字幕テストです。"),
        ("cp1256", "مرحبا بكم في هذا الفيلم الرائع"),
    ):
        legacy_header = (
            "[Script Info]\n"
            f"Title: {title}\n"
            "ScriptType: v4.00+\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1\n"
        ).encode(enc)
        stream = _FakeStream(0, "ass", extradata=legacy_header)
        packets = [_FakePacket(b"0,0,Default,,0,0,0,,Hello", pts=1000, duration=1000)]
        container = _FakeContainer(stream, packets)
        monkeypatch.setattr(pyav_mod.av, "open", lambda _p, c=container: c)

        out = tmp_path / f"legacy_{enc}.ass"
        fmt = pyav_extract_track("dummy.mkv", 0, str(out))
        assert fmt == "ass"
        content = out.read_text(encoding="utf-8-sig")
        assert title in content
        assert "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello" in content


@pytest.mark.skipif(not os.path.exists(TEST_MKV), reason="test MKV not present")
def test_list_and_detect(tmp_path):
    tracks = list_subtitle_tracks(TEST_MKV)
    assert tracks
    assert all(t.codec_family in ("ass", "ssa", "srt") for t in tracks)

    # This track is true ASS (v4+); it must not be reported as SSA even though
    # PyAV labels the codec "ssa".
    assert tracks[0].codec_family == "ass"

    gst = {"index": 0, "language": "eng", "codec": "application/x-ass", "title": None}
    assert detect_format(TEST_MKV, gst) == "ass"


@pytest.mark.skipif(not os.path.exists(TEST_MKV), reason="test MKV not present")
def test_gst_codec_substation_alpha_is_recognised(tmp_path):
    # GStreamer commonly reports ASS/SSA tracks as "SubStation Alpha".
    gst = {"index": 0, "language": "eng", "codec": "SubStation Alpha", "title": None}
    assert detect_format(TEST_MKV, gst) == "ass"

    out = tmp_path / "out.ass"
    fmt = extract_track_by_gst(TEST_MKV, gst, str(out))
    assert fmt == "ass"
    assert out.exists()


@pytest.mark.skipif(not os.path.exists(TEST_MKV), reason="test MKV not present")
def test_extract_matches_mkvextract(tmp_path):
    gst = {"index": 0, "language": "eng", "codec": "application/x-ass", "title": None}
    out = tmp_path / "out.ass"
    fmt = extract_track_by_gst(TEST_MKV, gst, str(out))

    assert fmt == "ass"
    assert out.exists()

    content = out.read_text(encoding="utf-8-sig")
    # Styles and override codes must be preserved (the original SRT bug lost these).
    assert "[V4+ Styles]" in content
    assert "Dialogue:" in content
    assert "{\\an8}" in content

    # Output should be identical to mkvextract (ignoring BOM and blank lines).
    ref = open(REF_ASS, encoding="utf-8-sig").read().splitlines()
    got = content.splitlines()
    ref_n = [line for line in ref if line.strip()]
    got_n = [line for line in got if line.strip()]
    assert got_n == ref_n
