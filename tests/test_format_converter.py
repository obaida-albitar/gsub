"""Tests for format converter."""

from gsub.models import SubtitleDocument, SubtitleFormat, SubtitleEntry, TimeCode, ASSStyle
from gsub.converters import FormatConverter


class TestFormatConverter:
    """Test format conversion between SRT, ASS, and SSA."""
    
    def test_convert_same_format(self):
        """Test that converting to same format returns document unchanged."""
        doc = SubtitleDocument(format=SubtitleFormat.SRT)
        doc.entries.append(SubtitleEntry(
            index=1,
            start_time=TimeCode(0, 0, 1, 0),
            end_time=TimeCode(0, 0, 3, 0),
            text="Test subtitle"
        ))
        
        result = FormatConverter.convert(doc, SubtitleFormat.SRT)
        assert result.format == SubtitleFormat.SRT
        assert len(result.entries) == 1
    
    def test_convert_srt_to_ass(self):
        """Test converting SRT to ASS."""
        doc = SubtitleDocument(format=SubtitleFormat.SRT)
        doc.entries.append(SubtitleEntry(
            index=1,
            start_time=TimeCode(0, 0, 1, 0),
            end_time=TimeCode(0, 0, 3, 0),
            text="Hello World"
        ))
        doc.entries.append(SubtitleEntry(
            index=2,
            start_time=TimeCode(0, 0, 5, 0),
            end_time=TimeCode(0, 0, 7, 0),
            text="Second subtitle"
        ))
        
        result = FormatConverter.convert(doc, SubtitleFormat.ASS)
        
        assert result.format == SubtitleFormat.ASS
        assert len(result.entries) == 2
        assert result.entries[0].text == "Hello World"
        assert result.entries[1].text == "Second subtitle"
        
        # Should have default style
        assert len(result.styles) > 0
        assert result.styles[0].name == "Default"
        
        # Should have metadata
        assert result.metadata is not None
        assert "PlayResX" in result.metadata
        assert "PlayResY" in result.metadata
    
    def test_convert_ass_to_srt(self):
        """Test converting ASS to SRT strips styling."""
        doc = SubtitleDocument(format=SubtitleFormat.ASS)
        
        # Add style
        style = ASSStyle(
            name="Default",
            fontname="Arial",
            fontsize=20,
            primary_color="&H00FFFFFF",
            bold=True
        )
        doc.styles.append(style)
        
        # Add entries with style tags
        doc.entries.append(SubtitleEntry(
            index=1,
            start_time=TimeCode(0, 0, 1, 0),
            end_time=TimeCode(0, 0, 3, 0),
            text="{\\i1}Italic text{\\i0}",
            style="Default"
        ))
        
        result = FormatConverter.convert(doc, SubtitleFormat.SRT)
        
        assert result.format == SubtitleFormat.SRT
        assert len(result.entries) == 1
        # Style tags should be stripped
        assert result.entries[0].text == "Italic text"
        # No styles in SRT
        assert len(result.styles) == 0
    
    def test_convert_ass_to_ssa(self):
        """Test converting ASS to SSA preserves styles."""
        doc = SubtitleDocument(format=SubtitleFormat.ASS)
        
        style = ASSStyle(
            name="CustomStyle",
            fontname="Comic Sans",
            fontsize=24,
            primary_color="&H00FF0000"
        )
        doc.styles.append(style)
        
        doc.entries.append(SubtitleEntry(
            index=1,
            start_time=TimeCode(0, 0, 1, 0),
            end_time=TimeCode(0, 0, 3, 0),
            text="Styled text",
            style="CustomStyle"
        ))
        
        result = FormatConverter.convert(doc, SubtitleFormat.SSA)
        
        assert result.format == SubtitleFormat.SSA
        assert len(result.entries) == 1
        assert len(result.styles) == 1
        assert result.styles[0].name == "CustomStyle"
        assert result.entries[0].style == "CustomStyle"
    
    def test_convert_preserves_timing(self):
        """Test that conversion preserves timing information."""
        doc = SubtitleDocument(format=SubtitleFormat.SRT)
        
        start = TimeCode(0, 1, 23, 456)
        end = TimeCode(0, 1, 25, 789)
        
        doc.entries.append(SubtitleEntry(
            index=1,
            start_time=start,
            end_time=end,
            text="Test"
        ))
        
        result = FormatConverter.convert(doc, SubtitleFormat.ASS)
        
        assert result.entries[0].start_time.total_milliseconds == start.total_milliseconds
        assert result.entries[0].end_time.total_milliseconds == end.total_milliseconds
    
    def test_convert_strips_ass_tags(self):
        """Test that ASS override tags are stripped when converting to SRT."""
        doc = SubtitleDocument(format=SubtitleFormat.ASS)
        
        doc.entries.append(SubtitleEntry(
            index=1,
            start_time=TimeCode(0, 0, 1, 0),
            end_time=TimeCode(0, 0, 3, 0),
            text="{\\b1}Bold{\\b0} {\\i1}Italic{\\i0} {\\u1}Underline{\\u0}"
        ))
        
        result = FormatConverter.convert(doc, SubtitleFormat.SRT)
        
        # All tags should be stripped
        assert result.entries[0].text == "Bold Italic Underline"
    
    def test_convert_preserves_metadata_ass_to_ass(self):
        """Test that metadata is preserved when converting between ASS formats."""
        doc = SubtitleDocument(format=SubtitleFormat.ASS)
        doc.metadata = {
            "Title": "My Subtitle",
            "PlayResX": "1280",
            "PlayResY": "720"
        }
        
        doc.entries.append(SubtitleEntry(
            index=1,
            start_time=TimeCode(0, 0, 1, 0),
            end_time=TimeCode(0, 0, 3, 0),
            text="Test"
        ))
        
        result = FormatConverter.convert(doc, SubtitleFormat.SSA)
        
        assert result.metadata is not None
        assert result.metadata.get("Title") == "My Subtitle"
        assert result.metadata.get("PlayResX") == "1280"
    
    def test_convert_creates_default_style_for_srt(self):
        """Test that converting SRT to ASS creates a default style."""
        doc = SubtitleDocument(format=SubtitleFormat.SRT)
        doc.entries.append(SubtitleEntry(
            index=1,
            start_time=TimeCode(0, 0, 1, 0),
            end_time=TimeCode(0, 0, 3, 0),
            text="Test"
        ))
        
        result = FormatConverter.convert(doc, SubtitleFormat.ASS)
        
        assert len(result.styles) == 1
        default_style = result.styles[0]
        assert default_style.name == "Default"
        assert default_style.fontname == "Arial"
        assert default_style.fontsize == 52
        assert default_style.bold is True
        assert default_style.alignment == 2  # Bottom center
    
    def test_convert_marks_as_modified(self):
        """Test that conversion marks document as modified."""
        doc = SubtitleDocument(format=SubtitleFormat.SRT)
        doc.modified = False
        doc.entries.append(SubtitleEntry(
            index=1,
            start_time=TimeCode(0, 0, 1, 0),
            end_time=TimeCode(0, 0, 3, 0),
            text="Test"
        ))
        
        result = FormatConverter.convert(doc, SubtitleFormat.ASS)
        
        assert result.modified is True
    
    def test_convert_empty_document(self):
        """Test converting an empty document."""
        doc = SubtitleDocument(format=SubtitleFormat.SRT)
        
        result = FormatConverter.convert(doc, SubtitleFormat.ASS)
        
        assert result.format == SubtitleFormat.ASS
        assert len(result.entries) == 0
        assert len(result.styles) > 0  # Should still have default style
    
    def test_convert_preserves_multiple_styles(self):
        """Test that multiple styles are preserved in ASS to SSA conversion."""
        doc = SubtitleDocument(format=SubtitleFormat.ASS)
        
        doc.styles.append(ASSStyle(name="Style1", fontname="Arial", fontsize=20))
        doc.styles.append(ASSStyle(name="Style2", fontname="Comic Sans", fontsize=24))
        doc.styles.append(ASSStyle(name="Style3", fontname="Times New Roman", fontsize=18))
        
        doc.entries.append(SubtitleEntry(
            index=1,
            start_time=TimeCode(0, 0, 1, 0),
            end_time=TimeCode(0, 0, 3, 0),
            text="Test",
            style="Style2"
        ))
        
        result = FormatConverter.convert(doc, SubtitleFormat.SSA)
        
        assert len(result.styles) == 3
        assert result.styles[0].name == "Style1"
        assert result.styles[1].name == "Style2"
        assert result.styles[2].name == "Style3"
    
    def test_convert_preserves_margins(self):
        """Test that margin information is preserved during conversion."""
        doc = SubtitleDocument(format=SubtitleFormat.ASS)
        
        doc.styles.append(ASSStyle(name="Default", fontname="Arial", fontsize=20))
        
        doc.entries.append(SubtitleEntry(
            index=1,
            start_time=TimeCode(0, 0, 1, 0),
            end_time=TimeCode(0, 0, 3, 0),
            text="Test",
            style="Default",
            margin_l=10,
            margin_r=20,
            margin_v=30
        ))
        
        result = FormatConverter.convert(doc, SubtitleFormat.SSA)
        
        assert result.entries[0].margin_l == 10
        assert result.entries[0].margin_r == 20
        assert result.entries[0].margin_v == 30

    def test_convert_ass_to_srt_strips_drawings_comments_and_nbsp(self):
        """P0.5: ASS->SRT strips {\\p1}...{\\p0} drawings, skips comments, maps \\h to NBSP."""
        doc = SubtitleDocument(format=SubtitleFormat.ASS)
        doc.entries = [
            SubtitleEntry(
                1, TimeCode(0, 0, 0, 0), TimeCode(0, 0, 1, 0),
                "Author note", is_comment=True,
            ),
            SubtitleEntry(
                2, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 2, 0),
                r"{\p1}m 0 0 l 100 0 100 100{\p0}",
            ),
            SubtitleEntry(
                3, TimeCode(0, 0, 2, 0), TimeCode(0, 0, 4, 0),
                r"{\an7\p1}m 0 0 l 50 50{\p0}Visible\htext\NLine2",
            ),
        ]
        result = FormatConverter.convert(doc, SubtitleFormat.SRT)
        assert len(result.entries) == 1
        assert result.entries[0].index == 1
        assert result.entries[0].text == "Visible\u00a0text\nLine2"

    def test_convert_srt_to_ass_converts_html_and_assigns_default_style(self):
        """P0.5: SRT->ASS converts HTML tags/entities and assigns style='Default'."""
        doc = SubtitleDocument(format=SubtitleFormat.SRT)
        doc.entries = [
            SubtitleEntry(
                1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 3, 0),
                '<i>Italic</i> <b>Bold</b> <u>Under</u> <s>Strike</s><br/>'
                '<font color="#FF8000">Orange</font> &amp; <font color="red">Red</font>',
            ),
        ]
        result = FormatConverter.convert(doc, SubtitleFormat.ASS)
        assert result.entries[0].style == "Default"
        txt = result.entries[0].text
        assert r"{\i1}Italic{\i0}" in txt
        assert r"{\b1}Bold{\b0}" in txt
        assert r"{\u1}Under{\u0}" in txt
        assert r"{\s1}Strike{\s0}" in txt
        assert "\n" in txt
        assert r"{\c&H0080FF&}Orange{\c}" in txt
        assert "&" in txt and "&amp;" not in txt
        assert r"{\c&H0000FF&}Red{\c}" in txt

    def test_convert_ass_to_ssa_and_back_preserves_fields_and_script_type(self):
        """P0.5: ASS<->SSA preserves ScriptType, layer/actor/effect/is_comment, extra_sections."""
        doc = SubtitleDocument(format=SubtitleFormat.ASS)
        doc.metadata = {"Title": "Demo", "ScriptType": "v4.00+", "PlayResX": "1920"}
        doc.script_info_order = ["Title", "ScriptType", "PlayResX"]
        doc.script_info_comments = ["; Keep me"]
        doc.aegisub_project_garbage = {"Video File": "clip.mkv"}
        doc.extra_sections = {"[Aegisub Extradata]": ["Data: 0,Key,Val"]}
        doc.styles = [ASSStyle(name="Default")]
        doc.entries = [
            SubtitleEntry(
                1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 2, 0),
                "Note", style="Default", layer=3, actor="Bob", effect="fx", is_comment=True,
            )
        ]

        ssa_doc = FormatConverter.convert(doc, SubtitleFormat.SSA)
        assert ssa_doc.metadata["ScriptType"] == "v4.00"
        assert ssa_doc.script_info_comments == ["; Keep me"]
        assert ssa_doc.aegisub_project_garbage == {"Video File": "clip.mkv"}
        assert ssa_doc.extra_sections == {"[Aegisub Extradata]": ["Data: 0,Key,Val"]}
        assert ssa_doc.entries[0].layer == 3
        assert ssa_doc.entries[0].actor == "Bob"
        assert ssa_doc.entries[0].effect == "fx"
        assert ssa_doc.entries[0].is_comment is True

        ass_back = FormatConverter.convert(ssa_doc, SubtitleFormat.ASS)
        assert ass_back.metadata["ScriptType"] == "v4.00+"
        assert ass_back.entries[0].is_comment is True

    def test_convert_vtt_roundtrips_with_srt_and_ass(self):
        """P2.3: VTT <-> SRT and VTT <-> ASS/SSA conversions."""
        vtt = SubtitleDocument(format=SubtitleFormat.VTT)
        vtt.entries = [
            SubtitleEntry(
                1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 3, 0),
                "<v Alice><i>Hello</i> <c.hi>world</c></v>",
                cue_settings="align:start",
                identifier="c1",
            )
        ]

        srt = FormatConverter.convert(vtt, SubtitleFormat.SRT)
        assert srt.format == SubtitleFormat.SRT
        assert srt.entries[0].text == "<i>Hello</i> world"

        vtt_from_srt = FormatConverter.convert(srt, SubtitleFormat.VTT)
        assert vtt_from_srt.format == SubtitleFormat.VTT
        assert vtt_from_srt.entries[0].text == "<i>Hello</i> world"

        ass = FormatConverter.convert(vtt, SubtitleFormat.ASS)
        assert ass.format == SubtitleFormat.ASS
        assert ass.entries[0].style == "Default"
        assert ass.entries[0].text == r"{\i1}Hello{\i0} world"

        vtt_from_ass = FormatConverter.convert(ass, SubtitleFormat.VTT)
        assert vtt_from_ass.format == SubtitleFormat.VTT
        assert vtt_from_ass.entries[0].text == "Hello world"

    def test_convert_ass_to_srt_strips_drawing_with_pos_pbo_or_reset(self):
        """Regression: \\pos/\\pbo after \\p1 must not cancel drawing stripping, and \\r must end drawing."""
        doc = SubtitleDocument(format=SubtitleFormat.ASS)
        doc.entries = [
            SubtitleEntry(
                1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 2, 0),
                r"{\p1\pos(100,200)}m 0 0 l 100 100{\p0}",
            ),
            SubtitleEntry(
                2, TimeCode(0, 0, 3, 0), TimeCode(0, 0, 4, 0),
                r"{\p1\pbo-10}m 0 0 l 50 50{\p0}",
            ),
            SubtitleEntry(
                3, TimeCode(0, 0, 5, 0), TimeCode(0, 0, 6, 0),
                r"{\p1}m 0 0 l 25 25{\r}Visible",
            ),
        ]
        srt = FormatConverter.convert(doc, SubtitleFormat.SRT)
        assert [e.text for e in srt.entries] == ["Visible"]

    def test_srt_to_ass_font_size_and_face_stack_reset(self):
        """Regression: <font size> resets \\fs without stray {\\c}, <font face> emits no stray {\\c}."""
        from gsub.converters.format_converter import srt_to_ass_text

        assert srt_to_ass_text('<font size="24">Big</font> normal') == r"{\fs24}Big{\fs} normal"
        assert srt_to_ass_text('<font face="Georgia">Text</font>') == "Text"
        assert (
            srt_to_ass_text('<font color="red" size="24">Both</font> normal')
            == r"{\c&H0000FF&\fs24}Both{\c\fs} normal"
        )
        assert (
            srt_to_ass_text('<font color="red">Red <font size="24">Big</font> red</font>')
            == r"{\c&H0000FF&}Red {\fs24}Big{\fs} red{\c}"
        )
        assert (
            srt_to_ass_text('<font color="red">R <font color="blue">B</font> R</font>')
            == r"{\c&H0000FF&}R {\c&HFF0000&}B{\c&H0000FF&} R{\c}"
        )

    def test_ass_to_srt_handles_bare_p_reset_and_float_p_scale(self):
        """Regression: bare {\\p} ends drawing mode and float {\\p1.0} enters drawing mode."""
        doc = SubtitleDocument(format=SubtitleFormat.ASS)
        doc.entries = [
            SubtitleEntry(
                1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 2, 0),
                r"{\p1}m 0 0 l 100 100{\p}After bare p",
            ),
            SubtitleEntry(
                2, TimeCode(0, 0, 3, 0), TimeCode(0, 0, 4, 0),
                r"{\p1.0}m 0 0 l 50 50{\p0}After float p",
            ),
            SubtitleEntry(
                3, TimeCode(0, 0, 5, 0), TimeCode(0, 0, 6, 0),
                r"{\p1.0}m 0 0 l 50 50",
            ),
        ]
        srt = FormatConverter.convert(doc, SubtitleFormat.SRT)
        assert [e.text for e in srt.entries] == ["After bare p", "After float p"]

    def test_convert_copies_timecodes_instead_of_aliasing(self):
        """Regression: mutating converted TimeCode must not mutate the source document."""
        for src_fmt, dst_fmt in (
            (SubtitleFormat.SRT, SubtitleFormat.ASS),
            (SubtitleFormat.ASS, SubtitleFormat.SRT),
            (SubtitleFormat.ASS, SubtitleFormat.SSA),
            (SubtitleFormat.ASS, SubtitleFormat.VTT),
            (SubtitleFormat.SRT, SubtitleFormat.VTT),
        ):
            doc = SubtitleDocument(format=src_fmt)
            doc.entries.append(
                SubtitleEntry(1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 2, 0), "Hello")
            )
            converted = FormatConverter.convert(doc, dst_fmt)
            assert converted.entries[0].start_time is not doc.entries[0].start_time
            assert converted.entries[0].end_time is not doc.entries[0].end_time
            converted.entries[0].start_time.seconds = 59
            assert doc.entries[0].start_time.seconds == 1

    def test_convert_rtl_srt_and_vtt_to_ass_sets_encoding_minus_one(self):
        """Converting RTL SRT/VTT to ASS/SSA enables Encoding=-1 so inline tags preserve RTL order."""
        for src_fmt in (SubtitleFormat.SRT, SubtitleFormat.VTT):
            for dst_fmt in (SubtitleFormat.ASS, SubtitleFormat.SSA):
                rtl_doc = SubtitleDocument(format=src_fmt)
                rtl_doc.entries.append(
                    SubtitleEntry(
                        1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 3, 0),
                        "سطر <b>جديد</b>",
                    )
                )
                converted_rtl = FormatConverter.convert(rtl_doc, dst_fmt)
                assert converted_rtl.styles[0].encoding == -1
                assert converted_rtl.entries[0].text == r"سطر {\b1}جديد{\b0}"

                ltr_doc = SubtitleDocument(format=src_fmt)
                ltr_doc.entries.append(
                    SubtitleEntry(
                        1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 3, 0),
                        "Hello <b>world</b>",
                    )
                )
                converted_ltr = FormatConverter.convert(ltr_doc, dst_fmt)
                assert converted_ltr.styles[0].encoding == 1
