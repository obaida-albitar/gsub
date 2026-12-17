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
        assert "Title: ASS Title" in out
        assert "Language: fr" in out
        assert "00:00:01.000 --> 00:00:02.050" in out

    @pytest.mark.unit
    @pytest.mark.parser
    def test_vtt_double_blank_lines_preserve_blocks_and_identified_cues(self):
        content = (
            "WEBVTT\n\n\n"
            "REGION\n"
            "id:r1\n\n\n"
            "STYLE\n"
            "::cue { color: cyan; }\n\n\n"
            "NOTE after triple newline\n\n\n"
            "cue-1\n"
            "00:00:01.000 --> 00:00:02.000\n"
            "First\n\n \t \n"
            "cue-2\n"
            "00:00:03.000 --> 00:00:04.000\n"
            "Second\n"
        )
        doc = VTTParser.parse(content)
        assert doc.extra_sections["REGION"] == ["id:r1"]
        assert doc.extra_sections["STYLE"] == ["::cue { color: cyan; }"]
        assert doc.extra_sections["NOTE"] == ["after triple newline"]
        assert [(e.identifier, e.text) for e in doc.entries] == [
            ("cue-1", "First"),
            ("cue-2", "Second"),
        ]

    @pytest.mark.unit
    @pytest.mark.parser
    def test_vtt_empty_cue_before_identified_cue_roundtrips(self):
        doc = SubtitleDocument(
            format=SubtitleFormat.VTT,
            entries=[
                SubtitleEntry(1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 2, 0), ""),
                SubtitleEntry(
                    2,
                    TimeCode(0, 0, 3, 0),
                    TimeCode(0, 0, 4, 0),
                    "After empty",
                    identifier="cue-2",
                ),
            ],
        )
        serialized = VTTParser.serialize(doc)
        assert "\n\n\n" not in serialized
        doc2 = VTTParser.parse(serialized)
        assert len(doc2.entries) == 2
        assert doc2.entries[0].text == ""
        assert doc2.entries[1].identifier == "cue-2"
        assert doc2.entries[1].text == "After empty"

    @pytest.mark.unit
    @pytest.mark.parser
    def test_vtt_indented_note_and_header_title_roundtrip(self):
        content = (
            "WEBVTT\n"
            "Title: My WebVTT Track\n\n"
            "  NOTE hello world\n\n"
            "\tNOTE first line\n"
            "second line\n\n"
            "00:00:01.000 --> 00:00:02.000\n"
            "Hi\n"
        )
        doc = VTTParser.parse(content)
        assert doc.metadata["Title"] == "My WebVTT Track"
        assert doc.extra_sections["NOTE"] == ["hello world", "first line\nsecond line"]

        serialized = VTTParser.serialize(doc)
        assert "Title: My WebVTT Track" in serialized
        doc2 = VTTParser.parse(serialized)
        assert doc2.metadata["Title"] == "My WebVTT Track"
        assert doc2.extra_sections["NOTE"] == ["hello world", "first line\nsecond line"]

    @pytest.mark.unit
    @pytest.mark.parser
    def test_vtt_serialize_collapses_blank_lines_and_sanitizes_identifier(self):
        doc = SubtitleDocument(
            format=SubtitleFormat.VTT,
            entries=[
                SubtitleEntry(
                    1,
                    TimeCode(0, 0, 1, 0),
                    TimeCode(0, 0, 2, 0),
                    "Para 1\n\nPara 2\n  \nPara 3",
                    identifier="id-1\nline2 --> bad---->",
                ),
                SubtitleEntry(
                    2,
                    TimeCode(0, 0, 3, 0),
                    TimeCode(0, 0, 4, 0),
                    "Second",
                ),
            ],
        )
        serialized = VTTParser.serialize(doc)
        doc2 = VTTParser.parse(serialized)
        assert len(doc2.entries) == 2
        assert doc2.entries[0].text == "Para 1\nPara 2\nPara 3"
        assert "\n" not in doc2.entries[0].identifier
        assert "-->" not in doc2.entries[0].identifier
        assert doc2.entries[1].text == "Second"
