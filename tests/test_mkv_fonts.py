"""Tests for MKV font attachment extraction (gsub.extractors.mkv_fonts)."""

import os
import types

import pytest

from gsub.extractors import mkv_fonts


class _FakeAttachmentStream:
    def __init__(
        self,
        stream_type="attachment",
        name=None,
        mimetype=None,
        data=None,
        metadata=None,
        extradata=None,
    ):
        self.type = stream_type
        self.name = name
        self.mimetype = mimetype
        self.data = data
        self.metadata = metadata or {}
        self.codec_context = types.SimpleNamespace(extradata=extradata)


class _FakeContainer:
    def __init__(self, streams):
        self.streams = streams
        self.closed = False

    def close(self):
        self.closed = True


@pytest.mark.unit
class TestExtractMkvFonts:
    def test_extracts_font_attachments_by_mimetype_and_extension(self, monkeypatch):
        streams = [
            _FakeAttachmentStream(stream_type="video", name="v", data=b"vid"),
            _FakeAttachmentStream(
                name="Arial.ttf",
                mimetype="application/x-truetype-font",
                data=b"TTFDATA",
            ),
            _FakeAttachmentStream(
                name="NotoSans.otf",
                mimetype="application/octet-stream",
                data=b"OTFDATA",
            ),
            _FakeAttachmentStream(
                name=None,
                mimetype="font/sfnt",
                metadata={"filename": "Custom.woff2"},
                data=b"WOFF2DATA",
            ),
            _FakeAttachmentStream(
                name="cover.jpg",
                mimetype="image/jpeg",
                data=b"JPEGDATA",
            ),
            _FakeAttachmentStream(
                name="Empty.ttf",
                mimetype="font/ttf",
                data=b"",
            ),
        ]
        container = _FakeContainer(streams)
        fake_av = types.SimpleNamespace(open=lambda _p: container)
        monkeypatch.setattr(mkv_fonts, "av", fake_av)

        font_dir, paths = mkv_fonts.extract_mkv_fonts("/movie.mkv")
        try:
            assert container.closed
            assert font_dir is not None
            assert os.path.isdir(font_dir)
            names = sorted(os.path.basename(p) for p in paths)
            assert names == ["Arial.ttf", "Custom.woff2", "NotoSans.otf"]
            assert (
                open(os.path.join(font_dir, "Arial.ttf"), "rb").read() == b"TTFDATA"
            )
            assert not os.path.exists(os.path.join(font_dir, "cover.jpg"))
        finally:
            mkv_fonts.cleanup_font_dir(font_dir)

        assert not os.path.exists(font_dir)

    def test_sanitizes_path_traversal_and_handles_collisions(self, monkeypatch, tmp_path):
        streams = [
            _FakeAttachmentStream(
                name="../../etc/passwd/../../../EvilFont.ttf",
                mimetype="font/ttf",
                data=b"FONT1",
            ),
            _FakeAttachmentStream(
                name=r"C:\Windows\Fonts\EvilFont.ttf",
                mimetype="font/ttf",
                data=b"FONT2",
            ),
            _FakeAttachmentStream(
                name="..",
                mimetype="application/vnd.ms-opentype",
                data=b"FONT3",
            ),
        ]
        container = _FakeContainer(streams)
        monkeypatch.setattr(mkv_fonts, "av", types.SimpleNamespace(open=lambda _p: container))

        dest = tmp_path / "fonts"
        font_dir, paths = mkv_fonts.extract_mkv_fonts("/movie.mkv", dest_dir=str(dest))
        assert font_dir == str(dest)
        assert len(paths) == 3
        for p in paths:
            assert os.path.dirname(os.path.realpath(p)) == os.path.realpath(str(dest))
        basenames = sorted(os.path.basename(p) for p in paths)
        assert basenames == ["EvilFont.ttf", "EvilFont_1.ttf", "font_2.otf"]

    def test_no_fonts_returns_none_without_leaking_temp_dir(self, monkeypatch):
        streams = [
            _FakeAttachmentStream(stream_type="video"),
            _FakeAttachmentStream(
                name="poster.png", mimetype="image/png", data=b"PNG"
            ),
        ]
        container = _FakeContainer(streams)
        monkeypatch.setattr(mkv_fonts, "av", types.SimpleNamespace(open=lambda _p: container))

        font_dir, paths = mkv_fonts.extract_mkv_fonts("/no_fonts.mkv")
        assert font_dir is None
        assert paths == []
        assert container.closed

    def test_open_error_returns_none_and_empty_list(self, monkeypatch):
        def boom(_path):
            raise OSError("corrupt container")

        monkeypatch.setattr(mkv_fonts, "av", types.SimpleNamespace(open=boom))
        assert mkv_fonts.extract_mkv_fonts("/bad.mkv") == (None, [])

    def test_missing_pyav_returns_none(self, monkeypatch):
        monkeypatch.setattr(mkv_fonts, "av", None)
        assert mkv_fonts.extract_mkv_fonts("/movie.mkv") == (None, [])

    def test_cleanup_font_dir_tolerates_none_and_missing(self, tmp_path):
        mkv_fonts.cleanup_font_dir(None)
        mkv_fonts.cleanup_font_dir(str(tmp_path / "nonexistent"))

    def test_collision_loop_never_overwrites_existing_suffixed_font(
        self, monkeypatch, tmp_path
    ):
        streams = [
            _FakeAttachmentStream(name="Foo_2.ttf", mimetype="font/ttf", data=b"ORIG_FOO_2"),
            _FakeAttachmentStream(name="Foo.ttf", mimetype="font/ttf", data=b"ORIG_FOO"),
            _FakeAttachmentStream(name="Foo.ttf", mimetype="font/ttf", data=b"DUP_FOO"),
        ]
        container = _FakeContainer(streams)
        monkeypatch.setattr(mkv_fonts, "av", types.SimpleNamespace(open=lambda _p: container))

        dest = tmp_path / "fonts"
        font_dir, paths = mkv_fonts.extract_mkv_fonts("/movie.mkv", dest_dir=str(dest))
        assert font_dir == str(dest)
        assert sorted(os.path.basename(p) for p in paths) == [
            "Foo.ttf", "Foo_2.ttf", "Foo_3.ttf",
        ]
        assert (dest / "Foo_2.ttf").read_bytes() == b"ORIG_FOO_2"
        assert (dest / "Foo.ttf").read_bytes() == b"ORIG_FOO"
        assert (dest / "Foo_3.ttf").read_bytes() == b"DUP_FOO"

    def test_single_bad_attachment_does_not_discard_other_fonts(
        self, monkeypatch, tmp_path
    ):
        streams = [
            _FakeAttachmentStream(name="Good1.ttf", mimetype="font/ttf", data=b"G1"),
            _FakeAttachmentStream(name=("A" * 300) + ".ttf", mimetype="font/ttf", data=b"BAD"),
            _FakeAttachmentStream(name="Good2.ttf", mimetype="font/ttf", data=b"G2"),
        ]
        container = _FakeContainer(streams)
        monkeypatch.setattr(mkv_fonts, "av", types.SimpleNamespace(open=lambda _p: container))

        dest = tmp_path / "fonts"
        font_dir, paths = mkv_fonts.extract_mkv_fonts("/movie.mkv", dest_dir=str(dest))
        assert font_dir == str(dest)
        assert sorted(os.path.basename(p) for p in paths) == ["Good1.ttf", "Good2.ttf"]
        assert (dest / "Good1.ttf").read_bytes() == b"G1"
        assert (dest / "Good2.ttf").read_bytes() == b"G2"
