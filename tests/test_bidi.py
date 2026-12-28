"""Unit tests for RTL / BiDi subtitle helpers in gsub.bidi & gsub.text_operations."""

from __future__ import annotations

import pytest

from gsub.bidi import (
    ALM,
    LRE,
    LRM,
    PDF,
    RLE,
    RLM,
    detect_text_direction,
    fix_rtl_punctuation,
    strip_bidi_controls,
    wrap_ltr,
    wrap_rtl,
)
from gsub.commands.command import CommandManager
from gsub.commands.subtitle_commands import TransformTextCommand
from gsub.models import SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode
import gsub.text_operations as text_ops


@pytest.mark.unit
class TestDetectTextDirection:
    @pytest.mark.parametrize("text,fmt,expected", [
        ("مرحبا بالعالم!", SubtitleFormat.SRT, "rtl"),
        ("שלום עולם", SubtitleFormat.SRT, "rtl"),
        ("سلام دنیا", SubtitleFormat.SRT, "rtl"),
        ("<i>مرحبا بالعالم!</i>", SubtitleFormat.SRT, "rtl"),
        ("<b>- مرحبا</b>", SubtitleFormat.VTT, "rtl"),
        ("<lang ar>مرحبا بالعالم</lang>", SubtitleFormat.VTT, "rtl"),
        ("<00:01:02.345>مرحبا", SubtitleFormat.VTT, "rtl"),
        ("<01:02.345>مرحبا", SubtitleFormat.VTT, "rtl"),
        ("<v O'Connor>مرحبا 'عالم'</v>", SubtitleFormat.VTT, "rtl"),
        ("<c.loud>مرحبا 'هنا'</c>", SubtitleFormat.VTT, "rtl"),
        (r"{\i1\an8}مرحبا", SubtitleFormat.ASS, "rtl"),
        (r"{\p1}m 0 0 l 10 10{\p0}مرحبا", SubtitleFormat.ASS, "rtl"),
        ("Hello world", SubtitleFormat.SRT, "ltr"),
        (r"{\b1}Hello\Nمرحبا", SubtitleFormat.ASS, "ltr"),
        ("123 ... !?", SubtitleFormat.SRT, "neutral"),
        ("", SubtitleFormat.SRT, "neutral"),
        (r"{\an8}", SubtitleFormat.ASS, "neutral"),
        (f"{RLM}123", SubtitleFormat.SRT, "rtl"),
    ])
    def test_detect_text_direction(self, text, fmt, expected):
        assert detect_text_direction(text, fmt) == expected
        assert text_ops.detect_text_direction(text, fmt) == expected


@pytest.mark.unit
class TestFixRtlPunctuation:
    def test_moves_misplaced_leading_punctuation_and_anchors_with_rlm(self):
        assert fix_rtl_punctuation(".مرحبا بالعالم", SubtitleFormat.SRT) == f"مرحبا بالعالم.{RLM}"
        assert fix_rtl_punctuation("!كيف حالك", SubtitleFormat.SRT) == f"كيف حالك!{RLM}"
        assert fix_rtl_punctuation("؟أين أنت", SubtitleFormat.SRT) == "أين أنت؟"
        assert fix_rtl_punctuation("?أين أنت", SubtitleFormat.SRT) == f"أين أنت?{RLM}"
        assert fix_rtl_punctuation("،حسناً", SubtitleFormat.SRT) == f"حسناً،{RLM}"
        assert fix_rtl_punctuation("?!ماذا", SubtitleFormat.SRT) == f"ماذا?!{RLM}"

    def test_preserves_dialogue_dashes_and_continuation_ellipses(self):
        assert (
            fix_rtl_punctuation("- مرحبا!\n- أهلاً بك.", SubtitleFormat.SRT)
            == f"{RLM}- مرحبا!{RLM}\n{RLM}- أهلاً بك.{RLM}"
        )
        assert (
            fix_rtl_punctuation("- !مرحبا", SubtitleFormat.SRT)
            == f"{RLM}- مرحبا!{RLM}"
        )
        # Leading ellipsis is a continuation cue and must stay at logical start.
        assert (
            fix_rtl_punctuation("...وكانت النهاية", SubtitleFormat.SRT)
            == f"{RLM}...وكانت النهاية"
        )
        assert (
            fix_rtl_punctuation("انتظر...", SubtitleFormat.SRT)
            == f"انتظر...{RLM}"
        )
        assert (
            fix_rtl_punctuation("انتظر…", SubtitleFormat.SRT)
            == f"انتظر…{RLM}"
        )

    def test_does_not_duplicate_existing_trailing_punctuation(self):
        assert fix_rtl_punctuation("!مرحبا!", SubtitleFormat.SRT) == f"{RLM}!مرحبا!{RLM}"

    def test_handles_quotes_brackets_mixed_ltr_hebrew_and_persian(self):
        assert fix_rtl_punctuation('"مرحبا"', SubtitleFormat.SRT) == f'{RLM}"مرحبا"{RLM}'
        assert fix_rtl_punctuation("(مرحبا)", SubtitleFormat.SRT) == f"{RLM}(مرحبا){RLM}"
        assert fix_rtl_punctuation("الحلقة 13", SubtitleFormat.SRT) == f"الحلقة 13{RLM}"
        assert fix_rtl_punctuation("OK، مرحبا!", SubtitleFormat.SRT) == f"{RLM}OK، مرحبا!{RLM}"
        assert fix_rtl_punctuation("!שלום עולם", SubtitleFormat.SRT) == f"שלום עולם!{RLM}"
        assert fix_rtl_punctuation(".سلام دنیا", SubtitleFormat.SRT) == f"سلام دنیا.{RLM}"

    def test_leaves_non_rtl_and_english_dominant_lines_untouched(self):
        assert fix_rtl_punctuation("Hello, world!", SubtitleFormat.SRT) == "Hello, world!"
        assert fix_rtl_punctuation("Visit القاهرة today.", SubtitleFormat.SRT) == "Visit القاهرة today."
        assert fix_rtl_punctuation("123...", SubtitleFormat.SRT) == "123..."

    def test_preserves_ass_tags_escapes_and_srt_html_tags(self):
        ass = r"{\an8\i1}- !مرحبا\N.كيف حالك{\i0}"
        expected_ass = rf"{{\an8\i1}}{RLM}- مرحبا!{RLM}\Nكيف حالك.{RLM}{{\i0}}"
        assert fix_rtl_punctuation(ass, SubtitleFormat.ASS) == expected_ass

        srt = "<i>.مرحبا بالعالم</i><br/><b>- !أهلاً</b>"
        expected_srt = f"<i>مرحبا بالعالم.{RLM}</i><br/><b>{RLM}- أهلاً!{RLM}</b>"
        assert fix_rtl_punctuation(srt, SubtitleFormat.SRT) == expected_srt

        # ASS vector drawings remain completely untouched.
        drawing = r"{\p1}m 0 0 l 10 10{\p0}.مرحبا"
        assert fix_rtl_punctuation(drawing, SubtitleFormat.ASS) == rf"{{\p1}}m 0 0 l 10 10{{\p0}}مرحبا.{RLM}"

    def test_preserves_webvtt_lang_timestamps_and_voice_apostrophes(self):
        # <lang> tags must not leak Latin letters into RTL detection or punctuation placement.
        assert (
            fix_rtl_punctuation("<lang ar>!مرحبا</lang>", SubtitleFormat.VTT)
            == f"<lang ar>مرحبا!{RLM}</lang>"
        )
        assert (
            fix_rtl_punctuation("<lang.rtl ar-EG>.كيف حالك</lang>", SubtitleFormat.VTT)
            == f"<lang.rtl ar-EG>كيف حالك.{RLM}</lang>"
        )

        # WebVTT inline timestamps (HH:MM:SS.mmm and MM:SS.mmm) stay outside RLM anchoring.
        assert (
            fix_rtl_punctuation("<00:01:02.345>!مرحبا", SubtitleFormat.VTT)
            == f"<00:01:02.345>مرحبا!{RLM}"
        )
        assert (
            fix_rtl_punctuation("<00:01:02.345>- مرحبا", SubtitleFormat.VTT)
            == f"<00:01:02.345>{RLM}- مرحبا"
        )
        assert (
            fix_rtl_punctuation("<00:01:02.345>!مرحبا!", SubtitleFormat.VTT)
            == f"<00:01:02.345>{RLM}!مرحبا!{RLM}"
        )
        assert (
            fix_rtl_punctuation("<01:02.345>!مرحبا", SubtitleFormat.VTT)
            == f"<01:02.345>مرحبا!{RLM}"
        )

        # WebVTT <v> and <c> tags with apostrophes must not swallow dialogue text.
        assert (
            fix_rtl_punctuation("<v O'Connor>!مرحبا 'عالم'</v>", SubtitleFormat.VTT)
            == f"<v O'Connor>مرحبا 'عالم'!{RLM}</v>"
        )
        assert (
            fix_rtl_punctuation("<c.yellow>!مرحبا 'بك'</c>", SubtitleFormat.VTT)
            == f"<c.yellow>مرحبا 'بك'!{RLM}</c>"
        )

    @pytest.mark.parametrize("text,fmt", [
        (".مرحبا بالعالم", SubtitleFormat.SRT),
        ("- !مرحبا\n- .أهلاً بك", SubtitleFormat.SRT),
        ("...وكانت النهاية...", SubtitleFormat.SRT),
        (r"{\i1}- !مرحبا\N.كيف حالك{\i0}", SubtitleFormat.ASS),
        ("<i>!مرحبا</i> <b>بك</b>", SubtitleFormat.SRT),
        ("<lang ar>!مرحبا</lang>", SubtitleFormat.VTT),
        ("<00:01:02.345>- !مرحبا", SubtitleFormat.VTT),
        ("<v O'Connor>!مرحبا 'عالم'</v>", SubtitleFormat.VTT),
        (f"{RLE}.مرحبا{PDF}", SubtitleFormat.SRT),
        ("OK، مرحبا 13!", SubtitleFormat.SRT),
        ("Hello, world!", SubtitleFormat.SRT),
    ])
    def test_strictly_idempotent(self, text, fmt):
        once = fix_rtl_punctuation(text, fmt)
        twice = fix_rtl_punctuation(once, fmt)
        assert twice == once


@pytest.mark.unit
class TestWrapAndStripBidi:
    def test_wrap_rtl_and_ltr_preserve_tags_and_are_idempotent(self):
        ass = r"{\i1}مرحبا\Nعالم{\i0}"
        wrapped_rtl = wrap_rtl(ass, SubtitleFormat.ASS)
        assert wrapped_rtl == rf"{{\i1}}{RLE}مرحبا{PDF}\N{RLE}عالم{PDF}{{\i0}}"
        assert wrap_rtl(wrapped_rtl, SubtitleFormat.ASS) == wrapped_rtl

        # Switching RTL -> LTR replaces outer embedding cleanly without nesting.
        wrapped_ltr = wrap_ltr(wrapped_rtl, SubtitleFormat.ASS)
        assert wrapped_ltr == rf"{{\i1}}{LRE}مرحبا{PDF}\N{LRE}عالم{PDF}{{\i0}}"
        assert wrap_ltr(wrapped_ltr, SubtitleFormat.ASS) == wrapped_ltr

        srt = "<i>مرحبا</i>\n\n<b>عالم</b>"
        assert wrap_rtl(srt, SubtitleFormat.SRT) == f"<i>{RLE}مرحبا{PDF}</i>\n\n<b>{RLE}عالم{PDF}</b>"

        vtt = "<v O'Connor><00:01:02.345><lang ar>مرحبا 'عالم'</lang></v>"
        wrapped_vtt = wrap_rtl(vtt, SubtitleFormat.VTT)
        assert wrapped_vtt == f"<v O'Connor><00:01:02.345><lang ar>{RLE}مرحبا 'عالم'{PDF}</lang></v>"
        assert strip_bidi_controls(wrapped_vtt, SubtitleFormat.VTT) == vtt

    def test_wrap_skips_empty_and_drawing_only_lines(self):
        assert wrap_rtl("", SubtitleFormat.SRT) == ""
        assert wrap_rtl("   ", SubtitleFormat.SRT) == "   "
        drawing = r"{\p1}m 0 0 l 10 10{\p0}"
        assert wrap_rtl(drawing, SubtitleFormat.ASS) == drawing

    def test_strip_bidi_controls_removes_all_controls_preserving_tags(self):
        src = (
            f"{{\\i1}}{RLE}{RLM}{LRM}{ALM}مرحبا{PDF}\u2067\u2069"
            f"\\N\u202d\u202e\u2066\u2068عالم!{{\\i0}}"
        )
        assert strip_bidi_controls(src, SubtitleFormat.ASS) == r"{\i1}مرحبا\Nعالم!{\i0}"
        srt = f"<i>{RLE}{RLM}مرحبا!{RLM}{PDF}</i>"
        assert strip_bidi_controls(srt, SubtitleFormat.SRT) == "<i>مرحبا!</i>"


@pytest.mark.unit
@pytest.mark.command
def test_transform_text_command_bidi_modes_undo_redo():
    doc = SubtitleDocument(
        format=SubtitleFormat.ASS,
        entries=[
            SubtitleEntry(1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 3, 0), r"{\i1}.مرحبا"),
            SubtitleEntry(2, TimeCode(0, 0, 4, 0), TimeCode(0, 0, 6, 0), "Hello world"),
        ],
    )
    cm = CommandManager()

    cmd_fix = TransformTextCommand(doc, [0, 1], "fix_rtl_punctuation")
    assert cmd_fix.changed is True
    cm.execute(cmd_fix)
    assert doc.entries[0].text == rf"{{\i1}}مرحبا.{RLM}"
    assert doc.entries[1].text == "Hello world"

    # Re-running is a no-op (idempotent).
    assert TransformTextCommand(doc, [0, 1], "fix_rtl_punctuation").changed is False

    cmd_wrap = TransformTextCommand(doc, [0], "wrap_rtl")
    cm.execute(cmd_wrap)
    assert doc.entries[0].text == rf"{{\i1}}{RLE}مرحبا.{RLM}{PDF}"

    cmd_ltr = TransformTextCommand(doc, [0], "wrap_ltr")
    cm.execute(cmd_ltr)
    assert doc.entries[0].text == rf"{{\i1}}{LRE}مرحبا.{RLM}{PDF}"

    cmd_strip = TransformTextCommand(doc, [0], "strip_bidi")
    cm.execute(cmd_strip)
    assert doc.entries[0].text == r"{\i1}مرحبا."

    # Full undo stack restores original text step by step.
    assert cm.undo() is True
    assert doc.entries[0].text == rf"{{\i1}}{LRE}مرحبا.{RLM}{PDF}"
    assert cm.undo() is True
    assert doc.entries[0].text == rf"{{\i1}}{RLE}مرحبا.{RLM}{PDF}"
    assert cm.undo() is True
    assert doc.entries[0].text == rf"{{\i1}}مرحبا.{RLM}"
    assert cm.undo() is True
    assert doc.entries[0].text == r"{\i1}.مرحبا"
