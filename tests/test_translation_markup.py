"""Dedicated unit tests for subtitle markup protection, restoration, RTL polish, and SRT blank-line serialization."""

from __future__ import annotations

import re

import pytest

from gsub.bidi import RLM
from gsub.models import SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode
from gsub.parsers.srt_parser import SRTParser
from gsub.translation.markup import (
    ProtectedText,
    is_translatable_cue,
    post_process_rtl,
    protect_markup,
    restore_markup,
)


def _cue(text: str, idx: int = 1) -> SubtitleEntry:
    return SubtitleEntry(
        index=idx,
        start_time=TimeCode(0, 0, idx, 0),
        end_time=TimeCode(0, 0, idx + 1, 0),
        text=text,
    )


# ---------------------------------------------------------------------------
# Finding #2: WebVTT <v>, <c>, <lang> tags with apostrophes/quotes
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestWebVTTVoiceClassLangTags:
    def test_voice_tag_with_apostrophe_does_not_swallow_dialogue(self):
        src = "<v O'Connor>I'm here</v>"
        assert is_translatable_cue(_cue(src), SubtitleFormat.VTT) == (True, "")

        prot = protect_markup(src, SubtitleFormat.VTT)
        assert prot.had_markup is True
        assert prot.tokens == ("<v O'Connor>", "</v>")
        assert prot.text == "<t0/>I'm here<t1/>"
        assert restore_markup("<t0/>Estoy aquí<t1/>", prot) == "<v O'Connor>Estoy aquí</v>"

    def test_voice_tag_with_class_quotes_and_nested_html(self):
        src = '<v.loud O\'Brien "Chief">Don\'t <i>move</i>!</v>'
        assert is_translatable_cue(_cue(src), SubtitleFormat.VTT) == (True, "")

        prot = protect_markup(src, SubtitleFormat.VTT)
        assert prot.tokens == ('<v.loud O\'Brien "Chief">', "<i>", "</i>", "</v>")
        assert prot.text == "<t0/>Don't <t1/>move<t2/>!<t3/>"
        assert (
            restore_markup("<t0/>¡No te <t1/>muevas<t2/>!<t3/>", prot)
            == '<v.loud O\'Brien "Chief">¡No te <i>muevas</i>!</v>'
        )

    def test_class_and_lang_tags_with_apostrophe_in_dialogue(self):
        c_src = "<c.speaker>It's O'Connor's turn</c>"
        assert is_translatable_cue(_cue(c_src), SubtitleFormat.VTT) == (True, "")
        c_prot = protect_markup(c_src, SubtitleFormat.VTT)
        assert c_prot.tokens == ("<c.speaker>", "</c>")
        assert c_prot.text == "<t0/>It's O'Connor's turn<t1/>"

        lang_src = "<lang en-US>It's ready</lang>"
        assert is_translatable_cue(_cue(lang_src), SubtitleFormat.VTT) == (True, "")
        lang_prot = protect_markup(lang_src, SubtitleFormat.VTT)
        assert lang_prot.tokens == ("<lang en-US>", "</lang>")
        assert lang_prot.text == "<t0/>It's ready<t1/>"

    def test_tag_only_voice_cue_remains_non_translatable(self):
        ok, reason = is_translatable_cue(_cue("<v O'Connor>   </v>"), SubtitleFormat.VTT)
        assert ok is False
        assert reason == "Tag-only subtitle"

    def test_non_vtt_element_names_are_not_treated_as_tags(self):
        src = "<video>clip</video> <center>mid</center> <language>en</language>"
        prot = protect_markup(src, SubtitleFormat.VTT)
        assert prot.had_markup is False
        assert prot.text == src

    def test_unclosed_voice_tag_does_not_swallow_following_tag(self):
        src = "<v O'Connor <i>Hello</i>"
        prot = protect_markup(src, SubtitleFormat.VTT)
        assert prot.tokens == ("<i>", "</i>")
        assert prot.text == "<v O'Connor <t0/>Hello<t1/>"


# ---------------------------------------------------------------------------
# Finding #6: Collision-free placeholder prefix & wrapping duplication
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestPlaceholderCollisionAndWrapping:
    def test_default_prefix_remains_t_without_collision(self):
        prot = protect_markup("<i>Hello</i>", SubtitleFormat.SRT)
        assert prot.placeholder_prefix == "t"
        assert prot.text == "<t0/>Hello<t1/>"

    @pytest.mark.parametrize(
        "literal",
        ["<t0>", "<t0/>", "</t0>", "<T1/>", "<t 2>"],
    )
    def test_srt_literal_placeholder_switches_to_collision_free_prefix(self, literal):
        src = f"<i>Use {literal} here</i>"
        prot = protect_markup(src, SubtitleFormat.SRT)
        assert prot.had_markup is True
        assert prot.placeholder_prefix != "t"
        assert prot.placeholder_prefix.isalpha()
        assert literal in prot.text
        assert f"<{prot.placeholder_prefix}0/>" in prot.text

        translated = prot.text.replace("Use", "Usa").replace("here", "aquí")
        assert restore_markup(translated, prot) == f"<i>Usa {literal} aquí</i>"

    def test_ass_literal_placeholder_avoids_collision(self):
        src = r"{\an8}Show {\b1}<t0/>{\b0} literal{\r}"
        prot = protect_markup(src, SubtitleFormat.ASS)
        assert prot.placeholder_prefix == "gt"
        assert prot.text == "Show <gt0/><t0/><gt1/> literal"
        restored = restore_markup("Mostrar <gt0/><t0/><gt1/> literal", prot)
        assert restored == r"{\an8}Mostrar {\b1}<t0/>{\b0} literal{\r}"

    def test_cascading_prefix_collisions_fall_back_cleanly(self):
        src = "<i><t0> <gt1> <xt2> <mt3> <pt4> <zt5></i>"
        prot = protect_markup(src, SubtitleFormat.SRT)
        assert prot.placeholder_prefix == "gta"
        assert prot.text == "<gta0/><t0> <gt1> <xt2> <mt3> <pt4> <zt5><gta1/>"
        assert restore_markup(prot.text, prot) == src

    def test_plain_text_with_literal_t0_stays_unmodified(self):
        src = "Literal <t0/> without markup"
        prot = protect_markup(src, SubtitleFormat.SRT)
        assert prot.had_markup is False
        assert restore_markup("Literal <t0/> sin formato", prot) == "Literal <t0/> sin formato"

    def test_llm_wrapping_t0_does_not_duplicate_opening_token(self):
        prot = protect_markup("<i>Hello</i>", SubtitleFormat.SRT)
        # LLM wrapped text with <t0>...</t0> and dropped <t1/>
        assert restore_markup("<t0>Hola</t0>", prot) == "<i>Hola"
        # LLM wrapped text with <t0>...</t0> and kept <t1/>
        assert restore_markup("<t0>Hola</t0><t1/>", prot) == "<i>Hola</i>"
        # Self-closing followed by spurious closing </t0>
        assert restore_markup("<t0/>Hola</t0>", prot) == "<i>Hola"
        # Case/spacing variants on spurious closing wrapper
        assert restore_markup("<T0>Hola</ T 0 >", prot) == "<i>Hola"

    def test_llm_wrapping_with_non_default_prefix_does_not_duplicate(self):
        prot = protect_markup("<i>See <t0></i>", SubtitleFormat.SRT)
        assert prot.placeholder_prefix == "gt"
        assert restore_markup("<gt0>Ver <t0></gt0>", prot) == "<i>Ver <t0>"
        assert restore_markup("<gt0>Ver <t0></gt0><gt1/>", prot) == "<i>Ver <t0></i>"

    def test_bare_closing_placeholder_still_tolerated_when_unopened(self):
        prot = protect_markup("<i>Hello</i>", SubtitleFormat.SRT)
        # LLM mutated <t0/> into </t0> without an opening <t0>
        assert restore_markup("</t0>Hola<t1/>", prot) == "<i>Hola</i>"
        # A subsequent duplicate </t0> is stripped cleanly
        assert restore_markup("</t0>Hola</t0><t1/>", prot) == "<i>Hola</i>"

    def test_empty_placeholder_pair_restores_once(self):
        prot = protect_markup("Line 1<br/>Line 2", SubtitleFormat.SRT)
        assert restore_markup("Línea 1<t0></t0>Línea 2", prot) == "Línea 1<br/>Línea 2"

    def test_out_of_range_placeholders_left_verbatim(self):
        prot = protect_markup("<i>Hello</i>", SubtitleFormat.SRT)
        assert restore_markup("<t0>Hola</t0><t99/></t99>", prot) == "<i>Hola<t99/></t99>"


# ---------------------------------------------------------------------------
# Finding #15: post_process_rtl with WebVTT <lang>, timestamps, and <v>
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestPostProcessRtlWebVTT:
    def test_post_process_rtl_webvtt_lang_timestamp_and_voice(self):
        assert (
            post_process_rtl("<lang ar>!مرحبا</lang>", SubtitleFormat.VTT, "ar")
            == f"<lang ar>مرحبا!{RLM}</lang>"
        )
        assert (
            post_process_rtl("<00:01:02.345>!مرحبا", SubtitleFormat.VTT, "ar")
            == f"<00:01:02.345>مرحبا!{RLM}"
        )
        assert (
            post_process_rtl("<00:01:02.345>- مرحبا", SubtitleFormat.VTT, "ar")
            == f"<00:01:02.345>{RLM}- مرحبا"
        )
        assert (
            post_process_rtl("<v O'Connor>!مرحبا 'عالم'</v>", SubtitleFormat.VTT, "ar")
            == f"<v O'Connor>مرحبا 'عالم'!{RLM}</v>"
        )
        # Non-RTL target language remains untouched
        assert (
            post_process_rtl("<lang en>!Hello</lang>", SubtitleFormat.VTT, "en")
            == "<lang en>!Hello</lang>"
        )


# ---------------------------------------------------------------------------
# Finding #16: Blank-line normalization in restore_markup & SRTParser.serialize
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestBlankLineSanitization:
    @pytest.mark.parametrize("fmt", [SubtitleFormat.SRT, SubtitleFormat.VTT])
    def test_restore_markup_collapses_blank_lines_for_plain_and_tagged_srt_vtt(self, fmt):
        plain = protect_markup("Line 1\nLine 2", fmt)
        assert restore_markup("Línea 1\n\nLínea 2", plain) == "Línea 1\nLínea 2"
        assert restore_markup("Línea 1\r\n \t \r\nLínea 2\rLínea 3", plain) == (
            "Línea 1\nLínea 2\nLínea 3"
        )
        assert restore_markup("\n  \nLínea 1\n\nLínea 2\n\n", plain) == "Línea 1\nLínea 2"

        tagged = protect_markup("<i>Line 1</i>\n<b>Line 2</b>", fmt)
        assert (
            restore_markup("<t0/>Línea 1<t1/>\r\n\r\n<t2/>Línea 2<t3/>", tagged)
            == "<i>Línea 1</i>\n<b>Línea 2</b>"
        )

    def test_restore_markup_preserves_normal_single_newlines(self):
        prot = protect_markup("Line 1\nLine 2", SubtitleFormat.SRT)
        assert restore_markup("Línea 1\nLínea 2", prot) == "Línea 1\nLínea 2"

    def test_restore_markup_ass_does_not_alter_ass_newlines(self):
        prot = protect_markup(r"{\i1}Hello{\i0}", SubtitleFormat.ASS)
        assert restore_markup("Hola\n\nMundo", prot) == r"{\i1}Hola" + "\n\n" + r"Mundo{\i0}"

    def test_manual_protected_text_without_fmt_stays_backwards_compatible(self):
        manual = ProtectedText(text="<t0/>Hi", tokens=("<i>",), had_markup=True)
        assert restore_markup("<t0/>Hola", manual) == "<i>Hola"

    def test_srt_serialize_collapses_blank_lines_and_normalizes_crlf(self):
        doc = SubtitleDocument(
            format=SubtitleFormat.SRT,
            entries=[
                _cue("Line 1\n\nLine 2\n  \t \nLine 3", idx=1),
                _cue("\r\nLine A\r\n\r\nLine B\rLine C\r\n", idx=2),
                _cue("Simple cue", idx=3),
            ],
        )
        serialized = SRTParser.serialize(doc)
        assert "\r" not in serialized

        # Strict SRT splitting on blank lines must see exactly 3 valid blocks.
        strict_blocks = [b for b in re.split(r"\n\n+", serialized.strip()) if b.strip()]
        assert len(strict_blocks) == 3

        doc2 = SRTParser.parse(serialized)
        assert len(doc2.entries) == 3
        assert doc2.entries[0].text == "Line 1\nLine 2\nLine 3"
        assert doc2.entries[1].text == "Line A\nLine B\nLine C"
        assert doc2.entries[2].text == "Simple cue"
