"""GTK-free tests for the headless ASS compatibility validator and helpers."""

import pytest
from gsub.parsers.ass_validator import (
    validate_document,
    CompatIssue,
    fix_color,
    clamp_blur,
    strip_fsp,
)
from gsub.parsers.ass_tags import extract_override_tags, get_positioning, has_unbalanced_braces
from gsub.utils import parse_ass_color, is_valid_ass_color, format_ass_color
from gsub.models import SubtitleDocument, ASSStyle, SubtitleEntry, SubtitleFormat, TimeCode
from gsub.parsers.ass_parser import ASSParser


def make_doc(entries_text=None, styles=None, meta=None):
    doc = SubtitleDocument(format=SubtitleFormat.ASS)
    doc.metadata.update(meta or {})
    for s in (styles or [ASSStyle()]):
        doc.styles.append(s)
    if entries_text:
        for i, t in enumerate(entries_text, 1):
            doc.entries.append(SubtitleEntry(index=i, start_time=TimeCode(0, 0, 1, 0),
                                             end_time=TimeCode(0, 0, 2, 0), style='Default', text=t))
    return doc


@pytest.mark.unit
@pytest.mark.parser
class TestAssColors:
    def test_parse_8digit_alpha_zero(self):
        assert parse_ass_color("&H00FFFFFF") == (255, 255, 255, 0)

    def test_parse_6digit_alpha_zero(self):
        assert parse_ass_color("&HFFFFFF") == (255, 255, 255, 0)

    def test_parse_hash_is_none(self):
        assert parse_ass_color("#FF00FF") is None

    def test_is_valid_true_false(self):
        assert is_valid_ass_color("&H00FFFFFF") is True
        assert is_valid_ass_color("#FF00FF") is False

    def test_format_parse_roundtrip(self):
        s = format_ass_color(255, 255, 255, 0)
        assert s == "&H00FFFFFF"
        assert parse_ass_color(s) == (255, 255, 255, 0)


@pytest.mark.unit
@pytest.mark.parser
class TestAssTags:
    def test_extract_pos_and_bold(self):
        tags = {t.name: t for t in extract_override_tags("{\\pos(1,2)\\b1}")}
        assert tags["pos"].args == ["1", "2"]
        assert tags["b"].args == ["1"]

    def test_get_positioning(self):
        pos = get_positioning("{\\pos(10,20)}hello")
        assert pos == {"kind": "pos", "x": 10.0, "y": 20.0}

    def test_get_positioning_skips_malformed_tag(self):
        # A malformed \pos must not hide a later valid directive.
        pos = get_positioning("{\\pos(bad,1)\\an5}")
        assert pos == {"kind": "an", "n": 5}
        assert get_positioning("{\\move(1,2,3)}") is None

    def test_unbalanced_braces(self):
        assert has_unbalanced_braces("{ \\pos(1,2) ") is True
        assert has_unbalanced_braces("{\\pos(1,2)}") is False

    def test_renderer_dependent_tag_extracted(self):
        tags = extract_override_tags("{\\iclip(0,0,100,100)}")
        assert any(t.name == "iclip" for t in tags)


@pytest.mark.unit
@pytest.mark.parser
class TestValidatorColors:
    def test_unknown_format(self):
        doc = make_doc(styles=[ASSStyle(name="Default", primary_color="#BAD")])
        assert any(iss.code == "color.unknown_format" for iss in validate_document(doc))

    def test_invisible_text(self):
        doc = make_doc(styles=[ASSStyle(name="Default", primary_color="&HFF000000")])
        assert any(iss.code == "color.invisible_text" for iss in validate_document(doc))


@pytest.mark.unit
@pytest.mark.parser
class TestValidatorFonts:
    def test_font_missing(self):
        doc = make_doc(styles=[ASSStyle(name="Default", fontname="Comic Sans")])
        issues = validate_document(doc, installed_fonts=["Arial"])
        assert any(iss.code == "font.missing" for iss in issues)

    def test_font_ok_when_none(self):
        doc = make_doc(styles=[ASSStyle(name="Default", fontname="Comic Sans")])
        assert not any(iss.code == "font.missing" for iss in validate_document(doc))

    def test_font_match_is_case_insensitive(self):
        # Renderers (and Pango) match font families case-insensitively, so a
        # differently-cased name must not be reported as missing.
        doc = make_doc(styles=[ASSStyle(name="Default", fontname="ARIAL")])
        assert not any(iss.code == "font.missing"
                       for iss in validate_document(doc, installed_fonts=["Arial"]))


@pytest.mark.unit
@pytest.mark.parser
class TestValidatorScales:
    def test_small_scale(self):
        doc = make_doc(styles=[ASSStyle(name="Default", scale_x=5)])
        assert any(iss.code == "style.small_scale" for iss in validate_document(doc))


@pytest.mark.unit
@pytest.mark.parser
class TestValidatorArabic:
    def test_arabic_spacing_style(self):
        doc = make_doc(entries_text=["مرحبا"],
                       styles=[ASSStyle(name="Default", spacing=2)])
        assert any(iss.code == "text.arabic_spacing" for iss in validate_document(doc))

    def test_arabic_spacing_override(self):
        doc = make_doc(entries_text=["{\\fsp2}مرحبا"],
                       styles=[ASSStyle(name="Default", spacing=0)])
        assert any(iss.code == "text.arabic_spacing" for iss in validate_document(doc))


@pytest.mark.unit
@pytest.mark.parser
class TestValidatorEmoji:
    def test_emoji(self):
        doc = make_doc(entries_text=["hello 😀 world"])
        assert any(iss.code == "text.emoji" for iss in validate_document(doc))


@pytest.mark.unit
@pytest.mark.parser
class TestValidatorTags:
    def test_pos_move_conflict(self):
        doc = make_doc(entries_text=["{\\pos(1,2)\\move(3,4,5,6)}"])
        assert any(iss.code == "tags.pos_move_conflict" for iss in validate_document(doc))

    def test_unbalanced_braces(self):
        doc = make_doc(entries_text=["{ \\pos(1,2) "])
        assert any(iss.code == "tags.unbalanced_braces" for iss in validate_document(doc))

    def test_excessive_blur(self):
        doc = make_doc(entries_text=["{\\blur20}"])
        assert any(iss.code == "tags.excessive_blur" for iss in validate_document(doc))

    def test_renderer_dependent(self):
        doc = make_doc(entries_text=["{\\iclip(0,0,100,100)}"])
        assert any(iss.code == "tags.renderer_dependent" for iss in validate_document(doc))

    def test_duplicate_position(self):
        doc = make_doc(entries_text=["{\\an5\\an7}"])
        assert any(iss.code == "tags.duplicate_position" for iss in validate_document(doc))

    def test_contradictory_bold(self):
        doc = make_doc(entries_text=["{\\b1\\b0}"])
        assert any(iss.code == "tags.contradictory_bold" for iss in validate_document(doc))

    def test_bold_toggle_across_blocks_is_valid(self):
        doc = make_doc(entries_text=["{\\b1}word{\\b0}"])
        assert not any(iss.code == "tags.contradictory_bold" for iss in validate_document(doc))

    def test_uppercase_bold_toggle_across_blocks_is_valid(self):
        doc = make_doc(entries_text=["{\\B1}word{\\B0}"])
        assert not any(iss.code == "tags.contradictory_bold" for iss in validate_document(doc))

    def test_uppercase_and_mixed_bold_in_same_block_is_flagged(self):
        doc = make_doc(entries_text=["{\\B1\\B0}word", "{\\b1\\B0}word"])
        flagged = [iss for iss in validate_document(doc) if iss.code == "tags.contradictory_bold"]
        assert [iss.entry_index for iss in flagged] == [1, 2]

    def test_duplicate_bold_in_same_block_is_flagged(self):
        doc = make_doc(entries_text=["{\\b1\\b1}word"])
        assert any(iss.code == "tags.contradictory_bold" for iss in validate_document(doc))


@pytest.mark.unit
@pytest.mark.parser
class TestValidatorPosition:
    def test_out_of_bounds(self):
        doc = make_doc(entries_text=["{\\pos(2000,2000)}"],
                       meta={"PlayResX": "1920", "PlayResY": "1080"})
        assert any(iss.code == "position.out_of_bounds" for iss in validate_document(doc))

    def test_in_bounds(self):
        doc = make_doc(entries_text=["{\\pos(100,100)}"],
                       meta={"PlayResX": "1920", "PlayResY": "1080"})
        assert not any(iss.code == "position.out_of_bounds" for iss in validate_document(doc))

    def test_float_playres_strings_still_enable_check(self):
        # "640.0" used to raise inside int() and silently disable the check.
        doc = make_doc(entries_text=["{\\pos(700,100)}"],
                       meta={"PlayResX": "640.0", "PlayResY": "480.0"})
        assert any(iss.code == "position.out_of_bounds" for iss in validate_document(doc))


@pytest.mark.unit
@pytest.mark.parser
class TestValidatorIntegration:
    def test_parse_and_validate(self):
        content = """[Script Info]
Title: Test
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,20,&H00FFFFFF,&H00000000,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.00,Default,,,0,0,0,,{\\pos(2000,5)}Hi
"""
        warnings = []
        doc = ASSParser.parse(content, warnings)
        issues = validate_document(doc)
        assert isinstance(issues, list)
        assert all(isinstance(i, CompatIssue) for i in issues)
        assert all(isinstance(i.code, str) for i in issues)
        assert any(i.code == "position.out_of_bounds" for i in issues)


@pytest.mark.unit
@pytest.mark.parser
class TestFixAttribution:
    """Only deterministically-fixable issues should carry a ``fix`` dict."""

    def _by_code(self, doc, installed_fonts=None):
        return {i.code: i for i in validate_document(doc, installed_fonts=installed_fonts)}

    def test_fixable_codes_have_fix(self):
        doc = make_doc(
            entries_text=["مرحبا {\\fsp2}", "{\\blur20}"],
            styles=[ASSStyle(name="Default", primary_color="#BAD", spacing=2)],
            meta={"PlayResX": "1920", "PlayResY": "1080"},
        )
        by = self._by_code(doc)
        assert by["color.unknown_format"].fix["kind"] == "color"
        assert by["color.unknown_format"].fix["field"] == "primary_color"
        assert by["text.arabic_spacing"].fix["kind"] == "spacing"
        assert by["tags.excessive_blur"].fix["kind"] == "blur"
        assert by["tags.excessive_blur"].fix["entry_index"] == 2

    def test_invisible_text_fix(self):
        doc = make_doc(styles=[ASSStyle(name="Default", primary_color="&HFF000000")])
        issue = self._by_code(doc)["color.invisible_text"]
        assert issue.fix == {"kind": "color", "field": "primary_color", "alpha": 0,
                             "style": "Default"}

    def test_color_fixes_carry_style_name(self):
        doc = make_doc(styles=[ASSStyle(name="Sign", primary_color="#BAD")])
        by = self._by_code(doc)
        assert by["color.unknown_format"].fix["style"] == "Sign"

    def test_non_fixable_codes_have_no_fix(self):
        doc = make_doc(
            entries_text=["😀", "{\\pos(1,2)\\move(3,4,5,6)}", "{\\pos(2000,2000)}",
                          "{\\an5\\an7}", "{\\b1\\b0}", "{ \\pos(1,2) ",
                          "{\\iclip(0,0,100,100)}"],
            styles=[ASSStyle(name="Default", fontname="Comic Sans", scale_x=5)],
            meta={"PlayResX": "1920", "PlayResY": "1080"},
        )
        by = self._by_code(doc, installed_fonts=["Arial"])
        for code in (
            "font.missing", "text.emoji", "position.out_of_bounds",
            "tags.pos_move_conflict", "tags.duplicate_position",
            "tags.contradictory_bold", "tags.unbalanced_braces",
            "tags.renderer_dependent", "style.small_scale",
        ):
            assert by[code].fix is None, f"{code} should not be auto-fixable"


@pytest.mark.unit
@pytest.mark.parser
class TestFixHelpers:
    def test_fix_color_unknown_uses_default(self):
        style = ASSStyle(name="Default", primary_color="#BAD")
        assert fix_color({"kind": "color", "field": "primary_color"}, style) == "&H00FFFFFF"

    def test_fix_color_invisible_sets_alpha(self):
        style = ASSStyle(name="Default", primary_color="&HFFFFFFFF")
        assert fix_color({"kind": "color", "field": "primary_color", "alpha": 0}, style) == "&H00FFFFFF"

    def test_clamp_blur_clamps_large_only(self):
        assert clamp_blur("{\\blur(20)\\b1} rest {\\blur(5)}") == "{\\blur(10)\\b1} rest {\\blur(5)}"

    def test_clamp_blur_handles_bare_form(self):
        # The tokenizer flags both \blur(20) and \blur20; the fix must too.
        assert clamp_blur("{\\blur20} text") == "{\\blur(10)} text"
        assert clamp_blur("{\\blur(20)} and {\\blur15}") == "{\\blur(10)} and {\\blur(10)}"

    def test_strip_fsp_removes_overrides(self):
        assert strip_fsp("hi {\\fsp(3)} there {\\fsp(2.5)}") == "hi {} there {}"

    def test_strip_fsp_handles_bare_form(self):
        assert strip_fsp("hi {\\fsp2} there") == "hi {} there"
        assert strip_fsp("{\\fsp(3)\\b1}{\\fsp4}") == "{\\b1}{}"


@pytest.mark.unit
@pytest.mark.parser
class TestValidationCacheAndParity:
    def test_cache_reuses_unchanged_entries_and_invalidates_on_mutations(self, monkeypatch):
        from gsub.parsers import ass_validator

        doc = make_doc(
            entries_text=[
                "{\\fscx120}Entry one",
                "{\\pos(100,100)}Entry two",
                "مرحبا",
            ],
            styles=[ASSStyle(name="Default", spacing=0)],
            meta={"PlayResX": "1920", "PlayResY": "1080"},
        )
        calls = []
        real_validate = ass_validator._validate_entry

        def spy(*args, **kwargs):
            calls.append(args[0])
            return real_validate(*args, **kwargs)

        monkeypatch.setattr(ass_validator, "_validate_entry", spy)

        # First pass validates all 3 entries.
        first = validate_document(doc)
        assert len(calls) == 3

        # Unchanged second pass hits cache for every entry.
        calls.clear()
        second = validate_document(doc)
        assert calls == []
        assert second == first

        # Shallow snapshot sharing cache_key=doc also hits the warmed cache.
        snapshot = SubtitleDocument(
            format=doc.format,
            entries=list(doc.entries),
            styles=list(doc.styles),
            metadata=dict(doc.metadata),
        )
        assert validate_document(snapshot, cache_key=doc) == first
        assert calls == []

        # Mutating one entry re-validates only that entry.
        doc.entries[1].text = "{\\blur25}Entry two"
        after_edit = validate_document(doc)
        assert calls == [2]
        assert any(i.code == "tags.excessive_blur" for i in after_edit)

        # Changing style spacing invalidates entries using that style.
        calls.clear()
        doc.styles[0].spacing = 2
        after_spacing = validate_document(doc)
        assert len(calls) == 3
        assert any(i.code == "text.arabic_spacing" for i in after_spacing)

        # Changing PlayRes invalidates cached position checks.
        calls.clear()
        doc.metadata["PlayResX"] = "50"
        doc.entries[0].text = "{\\pos(100,100)}Entry one"
        after_res = validate_document(doc)
        assert len(calls) == 3
        assert any(i.code == "position.out_of_bounds" for i in after_res)

    def test_single_pass_matches_legacy_checkers(self):
        doc = make_doc(
            entries_text=[
                "plain ascii text",
                "{\\fscx100\\t(0,100,\\blur25\\fscy50)}anim",
                "{\\pos(2500,100)\\move(0,0,10,10)}conflict",
                "{\\an5\\an8\\b1\\b0\\BLUR(15)}mixed",
                "مرحبا {\\fsp3} 😀",
                "{unbalanced \\org(10,20)",
                "{\\p1\\pos(50,50)}m 0 0 l 100 100",
                "{\\move(0,0,2000,500,0,100)}moved oob",
            ],
            styles=[ASSStyle(name="Default", spacing=1.5, scale_x=5, primary_color="#BAD")],
            meta={"PlayResX": "1920", "PlayResY": "1080"},
        )

        issues = validate_document(doc)
        codes = [i.code for i in issues]
        assert "color.unknown_format" in codes
        assert "style.small_scale" in codes
        assert codes.count("text.arabic_spacing") == 2
        assert "text.emoji" in codes
        assert "tags.unbalanced_braces" in codes
        assert "tags.pos_move_conflict" in codes
        assert "tags.duplicate_position" in codes
        assert "tags.contradictory_bold" in codes
        assert codes.count("tags.excessive_blur") == 2  # entry 2 (\t blur25) + entry 4 (BLUR 15)
        assert codes.count("position.out_of_bounds") == 2  # entry 3 (\pos) + entry 8 (\move)
        # Recursive \t(...) inspection captures fscy inside \t.
        entry2_renderer = next(
            i for i in issues if i.code == "tags.renderer_dependent" and i.entry_index == 2
        )
        assert "fscy" in entry2_renderer.message
        # Every entry-level issue carries 1-based entry_index.
        for issue in issues:
            if issue.location.startswith("Dialogue entry"):
                assert isinstance(issue.entry_index, int) and issue.entry_index >= 1
            else:
                assert issue.entry_index is None


@pytest.mark.unit
@pytest.mark.parser
class TestNewValidatorChecksAndSrt:
    def test_entry_index_populated_on_all_entry_issues(self):
        doc = make_doc(
            entries_text=[
                "plain",
                "{\\blur20\\iclip(0,0,10,10)\\pos(5000,5000)\\an5\\an8\\b1\\b0}😀",
                "مرحبا {\\fsp3}",
                "{unbalanced",
            ],
            meta={"PlayResX": "1920", "PlayResY": "1080"},
        )
        issues = validate_document(doc)
        entry_issues = [i for i in issues if i.entry_index is not None]
        assert entry_issues
        assert {i.entry_index for i in entry_issues} == {2, 3, 4}

    def test_undefined_style_and_inverted_timing(self):
        doc = make_doc(entries_text=["Hello"])
        doc.entries[0].style = "MissingStyle"
        doc.entries[0].start_time = TimeCode(0, 0, 5, 0)
        doc.entries[0].end_time = TimeCode(0, 0, 2, 0)
        codes = {i.code: i for i in validate_document(doc)}
        assert "style.undefined" in codes
        assert codes["style.undefined"].entry_index == 1
        assert "timing.inverted" in codes
        assert codes["timing.inverted"].entry_index == 1

    def test_playres_missing_flagged_when_coord_tags_used(self):
        doc = make_doc(entries_text=["{\\pos(100,100)}Hi"])
        issues = validate_document(doc)
        assert any(i.code == "metadata.playres_missing" and i.entry_index is None for i in issues)

    def test_move_checks_start_and_end_bounds(self):
        doc = make_doc(
            entries_text=["{\\move(-50,100,200,200)}start oob", "{\\move(100,100,2500,200)}end oob"],
            meta={"PlayResX": "1920", "PlayResY": "1080"},
        )
        oob = [i for i in validate_document(doc) if i.code == "position.out_of_bounds"]
        assert [i.entry_index for i in oob] == [1, 2]

    def test_an_before_pos_still_checks_position_bounds(self):
        """Regression: an alignment tag (\\an5) before \\pos(5000,5000) must not suppress bounds checking."""
        doc = make_doc(
            entries_text=["{\\an5\\pos(5000,5000)}Out of bounds"],
            meta={"PlayResX": "1920", "PlayResY": "1080"},
        )
        oob = [i for i in validate_document(doc) if i.code == "position.out_of_bounds"]
        assert len(oob) == 1 and oob[0].entry_index == 1

    def test_inline_color_validation_including_inside_t(self):
        doc = make_doc(entries_text=[
            "{\\c}reset ok {\\c&H00FF00&}valid",
            "{\\c#FF0000}bad",
            "{\\t(0,500,\\3cNOTACOLOR)}bad in t",
        ])
        bad_colors = [i for i in validate_document(doc) if i.code == "color.inline_invalid"]
        assert [i.entry_index for i in bad_colors] == [2, 3]

    def test_clamp_blur_and_strip_fsp_ignore_text_outside_braces(self):
        assert clamp_blur("Literal \\blur50 {\\blur20} end") == "Literal \\blur50 {\\blur(10)} end"
        assert strip_fsp("Literal \\fsp10 {\\fsp3\\b1} end") == "Literal \\fsp10 {\\b1} end"

    def test_clamp_blur_and_strip_fsp_are_case_insensitive(self):
        assert clamp_blur("{\\BLUR(15)}") == "{\\blur(10)}"
        assert clamp_blur("{\\BLUR(5)}") == "{\\BLUR(5)}"
        assert strip_fsp("{\\FSP3}") == "{}"
        assert strip_fsp("{\\FSP(3)\\b1}") == "{\\b1}"

    @pytest.mark.parametrize("fmt", [SubtitleFormat.SRT, SubtitleFormat.VTT])
    def test_srt_and_vtt_validation(self, fmt):
        doc = SubtitleDocument(
            format=fmt,
            entries=[
                SubtitleEntry(1, TimeCode(0, 0, 5, 0), TimeCode(0, 0, 2, 0), "{\\an8}<i>broken</b>"),
                SubtitleEntry(2, TimeCode(0, 0, 6, 0), TimeCode(0, 0, 8, 0), "<i>ok</i><br/>line2"),
            ],
        )
        issues = validate_document(doc)
        assert {i.code for i in issues} == {"timing.inverted", "srt.stray_ass_tags", "srt.unbalanced_tags"}
        assert all(i.entry_index == 1 for i in issues)

    def test_vtt_class_tags_and_optional_voice_closing_are_valid(self):
        doc = SubtitleDocument(
            format=SubtitleFormat.VTT,
            entries=[
                SubtitleEntry(
                    1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 2, 0),
                    "<v Speaker>Hello <c.loud>world</c></v>",
                ),
                SubtitleEntry(
                    2, TimeCode(0, 0, 3, 0), TimeCode(0, 0, 4, 0),
                    "<v Alice>Unclosed voice tag is spec-valid",
                ),
                SubtitleEntry(
                    3, TimeCode(0, 0, 5, 0), TimeCode(0, 0, 6, 0),
                    "<v.loud Bob><i.whisper>Whispered</i> and <c.yellow.bg_blue>styled</c>",
                ),
                SubtitleEntry(
                    4, TimeCode(0, 0, 7, 0), TimeCode(0, 0, 8, 0),
                    "<v Alice><i>still unclosed italic",
                ),
                SubtitleEntry(
                    5, TimeCode(0, 0, 9, 0), TimeCode(0, 0, 10, 0),
                    "Stray voice close</v>",
                ),
            ],
        )
        unbalanced = [i for i in validate_document(doc) if i.code == "srt.unbalanced_tags"]
        assert [i.entry_index for i in unbalanced] == [4, 5]

    def test_nested_t_and_fallback_t_do_not_duplicate_issues_or_false_bold(self):
        doc = make_doc(entries_text=[
            r"{\t(0,500,\t(100,200,\blur25\c#BAD))}nested",
            r"{\t(0,500,\t(100,400,\t(200,300,\blur25\c#BAD)))}deep",
            r"{\t(0,500,\blur25\c#BAD)} {unbalanced",
            r"{\t(0,500,\b1\b0)} {unbalanced",
        ])
        issues = validate_document(doc)
        assert [i.entry_index for i in issues if i.code == "tags.excessive_blur"] == [1, 2, 3]
        assert [i.entry_index for i in issues if i.code == "color.inline_invalid"] == [1, 2, 3]
        assert not any(i.code == "tags.contradictory_bold" for i in issues)

    def test_ass_comment_entries_skipped_during_validation(self):
        doc = make_doc(entries_text=["Visible line"])
        comment = SubtitleEntry(
            index=2,
            start_time=TimeCode(0, 0, 5, 0),
            end_time=TimeCode(0, 0, 1, 0),
            style="UndefinedTemplateStyle",
            text=r"{lua={a=1} \blur50 \c#BAD \pos(9999,9999)} مرحبا 😀",
            is_comment=True,
        )
        doc.entries.append(comment)
        assert validate_document(doc) == []

    def test_alphabetic_and_uppercase_invalid_inline_colors_detected(self):
        doc = make_doc(entries_text=[
            r"{\cRed}bad",
            r"{\cNOTACOLOR}bad",
            r"{\CRed}bad",
            r"{\1CRed}bad",
            r"{\c}{\C}{\1c}{\1C}{\1C&H00FF00&}valid",
        ])
        bad = [i for i in validate_document(doc) if i.code == "color.inline_invalid"]
        assert [i.entry_index for i in bad] == [1, 2, 3, 4]

    def test_clamp_blur_and_strip_fsp_signed_and_leading_dot_numbers(self):
        assert clamp_blur(r"{\blur+20} hi") == r"{\blur(10)} hi"
        assert clamp_blur(r"{\blur(+20)} hi") == r"{\blur(10)} hi"
        assert clamp_blur(r"{\blur.5} hi") == r"{\blur.5} hi"
        assert strip_fsp(r"{\fsp.5} hi") == r"{} hi"
        assert strip_fsp(r"{\fsp+2.5} hi") == r"{} hi"
        assert strip_fsp(r"{\fsp-.5} hi") == r"{} hi"

    def test_uppercase_clip_triggers_playres_missing_and_fsp_zero_float_ignored(self):
        doc_clip = make_doc(entries_text=[r"{\CLIP(0,0,100,100)}Hi"])
        assert any(i.code == "metadata.playres_missing" for i in validate_document(doc_clip))

        doc_fsp = make_doc(entries_text=[
            r"{\fsp0.0}مرحبا",
            r"{\fsp-0.0}مرحبا",
            r"{\FSP0.0}مرحبا",
            r"{\fsp.5}مرحبا",
        ])
        spacing_issues = [i for i in validate_document(doc_fsp) if i.code == "text.arabic_spacing"]
        assert [i.entry_index for i in spacing_issues] == [4]

    def test_ssa_v4_decimal_colors_accepted_by_validator(self):
        doc = SubtitleDocument(
            format=SubtitleFormat.SSA,
            styles=[
                ASSStyle(
                    name="Default",
                    primary_color="16777215",
                    secondary_color="255",
                    outline_color="65535",
                    back_color="0",
                )
            ],
        )
        assert validate_document(doc) == []

        # Same decimal string is still invalid in ASS v4+.
        ass_doc = make_doc(styles=[ASSStyle(name="Default", primary_color="16777215")])
        assert any(i.code == "color.unknown_format" for i in validate_document(ass_doc))


@pytest.mark.unit
@pytest.mark.parser
class TestValidatorRtlInlineEncoding:
    """Detection and caching for RTL text with mid-line visual override tags."""

    def test_arabic_midline_color_flagged_when_encoding_not_minus_one(self):
        for enc in (1, 0, 178):
            doc = make_doc(
                entries_text=[r"مرحبا {\c&H0000FF&}بالعالم"],
                styles=[ASSStyle(name="Default", encoding=enc)],
            )
            issues = [i for i in validate_document(doc) if i.code == "text.rtl_inline_encoding"]
            assert len(issues) == 1
            iss = issues[0]
            assert iss.location == "Style 'Default'"
            assert iss.entry_index == 1
            assert iss.fix == {"kind": "encoding", "style": "Default", "encoding": -1}
            assert "-1" in iss.message
            assert iss.suggestion and "-1" in iss.suggestion

    def test_hebrew_and_various_midline_visual_tags_flagged(self):
        samples = [
            r"שלום {\c&H00FF00&}עולם",
            r"שלום {\b1}עולם{\b0}",
            r"مرحبا {\fs32}بكم",
            r"{\c&H00FF00&}أهلا{\c} وسهلا",
            r"مرحبا {\t(0,500,\c&H0000FF&)}بكم",
            r"مرحبا {\r}بكم",
            r"مرحبا {\bord4}بكم",
            r"مرحبا {\alpha&H80&}بكم",
        ]
        for text in samples:
            doc = make_doc(entries_text=[text], styles=[ASSStyle(name="Default", encoding=1)])
            issues = [i for i in validate_document(doc) if i.code == "text.rtl_inline_encoding"]
            assert len(issues) == 1, f"Expected rtl_inline_encoding for {text!r}"

    def test_not_flagged_for_plain_rtl_leading_only_ltr_or_encoding_minus_one(self):
        # Plain RTL without override tags.
        doc_plain = make_doc(entries_text=["مرحبا بالعالم", "שלום עולם"])
        assert not any(i.code == "text.rtl_inline_encoding" for i in validate_document(doc_plain))

        # Leading-only tags, whole-line paired tags, multi-line leading tags,
        # punctuation-prefixed styled lines, comments, and layout-only tags.
        safe_rtl = [
            r"{\c&H0000FF&}مرحبا بالعالم",
            r"{\b1}مرحبا بالعالم{\b0}",
            r"{\an8}{\c&H0000FF&}مرحبا بالعالم",
            "{\\fs30}سطر أول\n{\\fs22}سطر ثاني",
            r"- {\i1}مرحبا بالعالم{\i0}",
            r"({\c&H00FFFF&}موسيقى هادئة{\c})",
            r"مرحبا {comment only}بالعالم",
            r"مرحبا {\an8}بالعالم",
            r"{\p1}m 0 0 l 10 10{\p0}مرحبا بالعالم",
        ]
        doc_safe = make_doc(entries_text=safe_rtl, styles=[ASSStyle(name="Default", encoding=1)])
        assert not any(i.code == "text.rtl_inline_encoding" for i in validate_document(doc_safe))

        # English / non-ASCII LTR with mid-line tags (including stray RLM or Arabic comment).
        ltr_samples = [
            r"Hello {\c&H0000FF&}world",
            r"Café {\b1}naïve{\b0}",
            r"Hello {\c&H0000FF&}world {مرحبا}",
            "Hello \u200f{\\c&H0000FF&}world",
        ]
        doc_ltr = make_doc(entries_text=ltr_samples, styles=[ASSStyle(name="Default", encoding=1)])
        assert not any(i.code == "text.rtl_inline_encoding" for i in validate_document(doc_ltr))

        # RTL with mid-line tags when style already has Encoding = -1.
        doc_ok = make_doc(
            entries_text=[r"مرحبا {\c&H0000FF&}بالعالم", r"שלום {\b1}עולם{\b0}"],
            styles=[ASSStyle(name="Default", encoding=-1)],
        )
        assert not any(i.code == "text.rtl_inline_encoding" for i in validate_document(doc_ok))

    def test_leading_fe_minus_one_suppresses_unless_reset_by_r(self):
        # Leading \fe-1 suppresses the warning even when style.encoding == 1.
        doc_fe = make_doc(
            entries_text=[
                r"{\fe-1}مرحبا {\c&H0000FF&}بالعالم",
                "{\\fe-1}سطر أول\nمرحبا {\\c&H0000FF&}بالعالم",
            ],
            styles=[ASSStyle(name="Default", encoding=1)],
        )
        assert not any(i.code == "text.rtl_inline_encoding" for i in validate_document(doc_fe))

        # Resetting \fe-1 mid-line with \r brings back style.encoding != -1 -> flagged.
        doc_reset = make_doc(
            entries_text=[r"{\fe-1}مرحبا {\r}بالعالم"],
            styles=[ASSStyle(name="Default", encoding=1)],
        )
        assert any(i.code == "text.rtl_inline_encoding" for i in validate_document(doc_reset))

        # Resetting to a named style whose encoding is -1 keeps whole-text layout -> not flagged.
        doc_reset_ok = make_doc(
            entries_text=[r"{\fe-1}مرحبا {\rRTLStyle}بالعالم"],
            styles=[ASSStyle(name="Default", encoding=1), ASSStyle(name="RTLStyle", encoding=-1)],
        )
        assert not any(i.code == "text.rtl_inline_encoding" for i in validate_document(doc_reset_ok))

    def test_one_issue_per_style_pointing_to_first_affected_cue_and_default_fallback(self):
        doc = SubtitleDocument(
            format=SubtitleFormat.ASS,
            styles=[
                ASSStyle(name="Default", encoding=1),
                ASSStyle(name="Arabic", encoding=178),
                ASSStyle(name="FixedRTL", encoding=-1),
            ],
            entries=[
                SubtitleEntry(1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 2, 0), "مرحبا", style="Default"),
                SubtitleEntry(2, TimeCode(0, 0, 2, 0), TimeCode(0, 0, 3, 0), r"أهلا {\c&H0000FF&}وسهلا", style=None),
                SubtitleEntry(3, TimeCode(0, 0, 3, 0), TimeCode(0, 0, 4, 0), r"שלום {\b1}עולם", style="Arabic"),
                SubtitleEntry(4, TimeCode(0, 0, 4, 0), TimeCode(0, 0, 5, 0), r"كلمة {\fs30}ثانية", style="Default"),
                SubtitleEntry(5, TimeCode(0, 0, 5, 0), TimeCode(0, 0, 6, 0), r"نص {\c&H00FF00&}سليم", style="FixedRTL"),
            ],
        )
        issues = [i for i in validate_document(doc) if i.code == "text.rtl_inline_encoding"]
        assert [(i.fix["style"], i.entry_index) for i in issues] == [
            ("Default", 2),
            ("Arabic", 3),
        ]
        assert "1 more" in issues[0].message

    def test_cache_invalidates_when_style_encoding_changes(self):
        doc = make_doc(
            entries_text=[r"مرحبا {\c&H0000FF&}بالعالم"],
            styles=[ASSStyle(name="Default", encoding=1)],
        )
        assert any(i.code == "text.rtl_inline_encoding" for i in validate_document(doc))

        doc.styles[0].encoding = -1
        assert not any(i.code == "text.rtl_inline_encoding" for i in validate_document(doc))

        doc.styles[0].encoding = 1
        assert any(i.code == "text.rtl_inline_encoding" for i in validate_document(doc))

    def test_ssa_document_flagged_for_rtl_midline_tags(self):
        doc = SubtitleDocument(
            format=SubtitleFormat.SSA,
            styles=[ASSStyle(name="Default", encoding=1)],
            entries=[
                SubtitleEntry(
                    1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 2, 0),
                    r"مرحبا {\c&H0000FF&}بالعالم", style="Default",
                ),
            ],
        )
        issues = [i for i in validate_document(doc) if i.code == "text.rtl_inline_encoding"]
        assert len(issues) == 1
        assert issues[0].fix == {"kind": "encoding", "style": "Default", "encoding": -1}

    def test_empty_styles_doc_flagged_for_rtl_midline_tags(self):
        doc = SubtitleDocument(
            format=SubtitleFormat.ASS,
            styles=[],
            entries=[
                SubtitleEntry(
                    1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 2, 0),
                    r"سطر {\fscx200}جديد{\fscx100}", style="Default",
                ),
            ],
        )
        issues = [i for i in validate_document(doc) if i.code == "text.rtl_inline_encoding"]
        assert len(issues) == 1
        assert issues[0].fix == {"kind": "encoding", "style": "Default", "encoding": -1}

    def test_find_styles_needing_rtl_encoding_covers_midline_reset_and_punctuation(self):
        from gsub.parsers.ass_validator import find_styles_needing_rtl_encoding

        styles = [
            ASSStyle(name="Default", encoding=1),
            ASSStyle(name="RTL", encoding=-1),
            ASSStyle(name="Other", encoding=178),
        ]

        # Exact user case: second Arabic word tagged (with or without end-of-line reset).
        assert find_styles_needing_rtl_encoding(
            r"سطر {\fscx200}جديد", "Default", styles, include_punctuation=True
        ) == ["Default"]
        assert find_styles_needing_rtl_encoding(
            r"سطر {\fscx200}جديد{\fscx100}", "Default", styles, include_punctuation=True
        ) == ["Default"]
        # First word tagged and mid-word tagged.
        assert find_styles_needing_rtl_encoding(
            r"{\fscx200}سطر{\fscx100} جديد", "Default", styles, include_punctuation=True
        ) == ["Default"]
        assert find_styles_needing_rtl_encoding(
            r"م{\c&H0000FF&}رح{\c}با", "Default", styles, include_punctuation=True
        ) == ["Default"]
        # Mid-line \rOther resets from RTL (-1) into Other (178): targets Other only.
        assert find_styles_needing_rtl_encoding(
            r"سطر {\rOther}جديد", "RTL", styles, include_punctuation=True
        ) == ["Other"]
        # Punctuation boundary splits caught when include_punctuation=True, ignored when False.
        assert find_styles_needing_rtl_encoding(
            r"- {\i1}سطر جديد{\i0}", "Default", styles, include_punctuation=False
        ) == []
        assert find_styles_needing_rtl_encoding(
            r"- {\i1}سطر جديد{\i0}", "Default", styles, include_punctuation=True
        ) == ["Default"]
        assert find_styles_needing_rtl_encoding(
            r"{\b1}سطر جديد{\b0}!", "Default", styles, include_punctuation=True
        ) == ["Default"]
        # Empty styles list falls back to entry style / Default.
        assert find_styles_needing_rtl_encoding(
            r"سطر {\fscx200}جديد", None, [], include_punctuation=True
        ) == ["Default"]
        # Safe cases return empty list.
        assert find_styles_needing_rtl_encoding(
            r"سطر {\fscx200}جديد{\fscx100}", "RTL", styles, include_punctuation=True
        ) == []
        assert find_styles_needing_rtl_encoding(
            r"{\fe-1}سطر {\fscx200}جديد", "Default", styles, include_punctuation=True
        ) == []
        assert find_styles_needing_rtl_encoding(
            r"Hello {\fscx200}world{\fscx100}", "Default", styles, include_punctuation=True
        ) == []
        assert find_styles_needing_rtl_encoding(
            "سطر جديد", "Default", styles, include_punctuation=True
        ) == []
        assert find_styles_needing_rtl_encoding(
            r"{\fscx200}سطر جديد", "Default", styles, include_punctuation=True
        ) == []

    def test_libass_renders_rtl_second_word_tag_in_correct_order_with_encoding_minus_one(self):
        """End-to-end libass check: 'سطر {\\fscx200}جديد{\\fscx100}' places 'سطر' to the right of 'جديد'."""
        import ctypes
        import ctypes.util
        from gsub.parsers.ass_parser import ASSParser

        lib_path = ctypes.util.find_library("ass")
        if not lib_path:
            pytest.skip("libass not available")

        libass = ctypes.CDLL(lib_path)

        class _AssImage(ctypes.Structure):
            pass

        _AssImage._fields_ = [
            ("w", ctypes.c_int),
            ("h", ctypes.c_int),
            ("stride", ctypes.c_int),
            ("bitmap", ctypes.POINTER(ctypes.c_ubyte)),
            ("color", ctypes.c_uint32),
            ("dst_x", ctypes.c_int),
            ("dst_y", ctypes.c_int),
            ("next", ctypes.POINTER(_AssImage)),
            ("type", ctypes.c_int),
        ]

        libass.ass_library_init.restype = ctypes.c_void_p
        libass.ass_renderer_init.argtypes = [ctypes.c_void_p]
        libass.ass_renderer_init.restype = ctypes.c_void_p
        libass.ass_set_storage_size.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        libass.ass_set_frame_size.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        libass.ass_set_fonts.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p,
            ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
        ]
        libass.ass_read_memory.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p,
        ]
        libass.ass_read_memory.restype = ctypes.c_void_p
        libass.ass_render_frame.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_longlong, ctypes.POINTER(ctypes.c_int),
        ]
        libass.ass_render_frame.restype = ctypes.POINTER(_AssImage)
        libass.ass_free_track.argtypes = [ctypes.c_void_p]
        libass.ass_renderer_done.argtypes = [ctypes.c_void_p]
        libass.ass_library_done.argtypes = [ctypes.c_void_p]

        def word_centers(encoding: int):
            doc = SubtitleDocument(
                format=SubtitleFormat.ASS,
                metadata={"PlayResX": "800", "PlayResY": "200"},
                styles=[
                    ASSStyle(
                        name="Default",
                        fontname="DejaVu Sans",
                        fontsize=60,
                        outline=0.0,
                        shadow=0.0,
                        alignment=5,
                        encoding=encoding,
                    )
                ],
                entries=[
                    SubtitleEntry(
                        1,
                        TimeCode(0, 0, 0, 0),
                        TimeCode(0, 0, 10, 0),
                        r"سطر {\fscx200}جديد{\fscx100}",
                        style="Default",
                    )
                ],
            )
            data = ASSParser.serialize(doc).encode("utf-8")
            lib = libass.ass_library_init()
            ren = libass.ass_renderer_init(lib)
            try:
                libass.ass_set_storage_size(ren, 800, 200)
                libass.ass_set_frame_size(ren, 800, 200)
                libass.ass_set_fonts(ren, None, b"sans-serif", 1, None, 1)
                track = libass.ass_read_memory(lib, data, len(data), None)
                try:
                    changed = ctypes.c_int(0)
                    img_ptr = libass.ass_render_frame(ren, track, 1000, ctypes.byref(changed))
                    centers = []
                    cur = img_ptr
                    while cur:
                        im = cur.contents
                        centers.append((im.dst_x + im.w / 2.0, im.w))
                        cur = im.next
                    return centers
                finally:
                    libass.ass_free_track(track)
            finally:
                libass.ass_renderer_done(ren)
                libass.ass_library_done(lib)

        # Two separate runs: first is "سطر" (narrower), second is stretched "جديد" (wider).
        runs_enc1 = word_centers(1)
        runs_enc_m1 = word_centers(-1)
        assert len(runs_enc1) == 2 and len(runs_enc_m1) == 2
        # With Encoding = 1, libass reverses RTL runs: "سطر" is to the LEFT of "جديد".
        assert runs_enc1[0][0] < runs_enc1[1][0]
        # With Encoding = -1, libass keeps RTL order: "سطر" is to the RIGHT of "جديد".
        assert runs_enc_m1[0][0] > runs_enc_m1[1][0]
        # And the stretched second word ("جديد") keeps its wider scaled width.
        assert runs_enc_m1[1][1] > runs_enc_m1[0][1]
