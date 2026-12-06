"""Unit tests for WebVTT (.vtt) parser and serializer."""

import pytest

from gsub.models import SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode
from gsub.parsers import VTTParser, parse_subtitle_document


class TestVTTParser:
    """Tests for WebVTT parsing and serialization (P2.3)."""

    @pytest.mark.unit
    @pytest.mark.parser
    def test_parse_basic_vtt_and_short_timestamps(self):
        content = (
            "\ufeffWEBVTT - Sample Track\n"
            "Kind: captions\n"
            "Language: en\n\n"
            "00:00.500 --> 00:02.000 align:start position:20%\n"
            "First <b>bold</b> cue\n\n"
            "cue-2\n"
            "01:02:03.450 --> 01:02:05.500\n"
            "Second line 1\n"
            "Second line 2\n"
        )
        doc, warnings = parse_subtitle_document(content, ".vtt", encoding="utf-8-sig")
        assert doc is not None
        assert warnings == []
        assert doc.format == SubtitleFormat.VTT
        assert doc.encoding == "utf-8-sig"
        assert doc.metadata["VTTHeader"] == "- Sample Track"
        assert doc.metadata["Kind"] == "captions"
        assert doc.metadata["Language"] == "en"
        assert len(doc.entries) == 2

        e1 = doc.entries[0]
        assert e1.start_time.total_milliseconds == 500
        assert e1.end_time.total_milliseconds == 2000
        assert e1.cue_settings == "align:start position:20%"
        assert e1.identifier == ""
        assert e1.text == "First <b>bold</b> cue"

        e2 = doc.entries[1]
        assert e2.identifier == "cue-2"
        assert e2.start_time == TimeCode(1, 2, 3, 450)
        assert e2.end_time == TimeCode(1, 2, 5, 500)
        assert e2.text == "Second line 1\nSecond line 2"

    @pytest.mark.unit
    @pytest.mark.parser
    def test_vtt_preserves_style_region_note_and_roundtrips(self):
        content = (
            "WEBVTT\n\n"
            "REGION\n"
            "id:fred\n"
            "width:40%\n\n"
            "STYLE\n"
            "::cue { color: yellow; }\n\n"
            "NOTE This is a comment\n\n"
            "intro\n"
            "00:00:01.000 --> 00:00:03.250 line:0\n"
            "<v Speaker>Hello <c.loud>world</c></v>\n"
        )
        doc = VTTParser.parse(content)
        assert "REGION" in doc.extra_sections
        assert "STYLE" in doc.extra_sections
        assert "NOTE" in doc.extra_sections
        assert len(doc.entries) == 1

        serialized = VTTParser.serialize(doc)
        assert serialized.startswith("WEBVTT\n")
        assert "REGION\nid:fred\nwidth:40%" in serialized
        assert "STYLE\n::cue { color: yellow; }" in serialized
        assert "NOTE This is a comment" in serialized
        assert "00:00:01.000 --> 00:00:03.250 line:0" in serialized

        doc2 = VTTParser.parse(serialized)
        assert doc2.extra_sections == doc.extra_sections
        assert len(doc2.entries) == 1
        assert doc2.entries[0].identifier == "intro"
        assert doc2.entries[0].cue_settings == "line:0"
        assert doc2.entries[0].text == "<v Speaker>Hello <c.loud>world</c></v>"

    @pytest.mark.unit
    @pytest.mark.parser
    def test_vtt_skips_invalid_blocks_and_handles_empty(self):
        assert VTTParser.parse("").entries == []

        content = (
            "WEBVTT\n\n"
            "not-a-timestamp\n"
            "ignored\n\n"
            "00:00:01,000 --> 00:00:02,000\n"
            "bad comma separator\n\n"
            "00:00:03.000 --> 00:00:04.000\n"
            "Valid cue\n"
        )
        doc = VTTParser.parse(content)
        assert len(doc.entries) == 1
        assert doc.entries[0].text == "Valid cue"

    @pytest.mark.unit
    @pytest.mark.parser
    def test_vtt_serialize_ignores_ass_metadata_keys(self):
        doc = SubtitleDocument(
            format=SubtitleFormat.VTT,
            metadata={"Title": "ASS Title", "PlayResX": "1920", "Language": "fr"},
            entries=[
                SubtitleEntry(
                    1,
                    TimeCode(0, 0, 1, 0),
                    TimeCode(0, 0, 2, 50),
                    "Bonjour",
                )
            ],
        )
        out = VTTParser.serialize(doc)
        assert "PlayResX" not in out
        assert "Language: fr" in out
        assert "00:00:01.000 --> 00:00:02.050" in out
