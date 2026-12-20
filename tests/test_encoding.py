"""Tests for robust subtitle text decoding."""

import os

import pytest

from gsub.parsers.encoding import decode_subtitle_text, detect_subtitle_encoding
from gsub.parsers import ASSParser


def test_decode_utf8_bom():
    raw = "\ufeff[Script Info]\nTitle: Test\n".encode("utf-8")
    assert decode_subtitle_text(raw) == "[Script Info]\nTitle: Test\n"


def test_decode_plain_utf8():
    raw = "Hello, world\n".encode("utf-8")
    assert decode_subtitle_text(raw) == "Hello, world\n"


def test_decode_utf16():
    raw = "[Script Info]\nTitle: Test\n".encode("utf-16")
    # Must not raise and must contain the expected content.
    text = decode_subtitle_text(raw)
    assert "Script Info" in text
    assert "Title: Test" in text


def test_decode_cp1252_fallback():
    # Accented Western-European text that is not valid UTF-8 (cp1252 only).
    raw = "Café déjà vu - naïve".encode("cp1252")
    text = decode_subtitle_text(raw)
    assert "Café" in text
    assert "naïve" in text


def test_decode_empty():
    assert decode_subtitle_text(b"") == ""


def test_decode_bom_utf8_with_invalid_body_never_raises():
    # A UTF-8 BOM followed by bytes that are not valid UTF-8: the decoder
    # must still return usable text (via the legacy fallbacks) instead of
    # raising. The exact replacement bytes depend on charset-normalizer's
    # best guess, so only the stable prefix is asserted.
    raw = b"\xef\xbb\xbf" + b"Hello " + b"\x81"
    text = decode_subtitle_text(raw)
    assert isinstance(text, str)
    assert text.startswith("Hello")


def test_decode_utf16_be_bom():
    raw = b"\xfe\xff" + "héllo wörld".encode("utf-16-be")
    text = decode_subtitle_text(raw)
    assert text == "héllo wörld"


def test_decode_undefined_cp1252_byte_never_raises():
    # 0x81 is undefined in strict cp1252; with charset-normalizer or the
    # replacement fallback the decoder still returns a string.
    raw = "Café".encode("cp1252") + b"\x81"
    assert isinstance(decode_subtitle_text(raw), str)


def test_ass_parse_bom_populates_metadata():
    content = "\ufeff[Script Info]\nTitle: My Show\nScriptType: v4.00+\n\n[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\nStyle: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello\n"
    doc = ASSParser.parse(content)
    assert doc.metadata.get("Title") == "My Show"
    assert doc.metadata.get("ScriptType") == "v4.00+"
    assert len(doc.entries) == 1


@pytest.mark.skipif(not os.path.exists(
    "/home/obaida/Anime/Undead Unluck Winter-hen/mkvextract_subtitle.ass"),
    reason="reference ASS not present")
def test_real_ass_metadata_loaded():
    path = "/home/obaida/Anime/Undead Unluck Winter-hen/mkvextract_subtitle.ass"
    with open(path, "rb") as fh:
        doc = ASSParser.parse(decode_subtitle_text(fh.read()))
    assert doc.metadata.get("Title") == "Freehold Quick TS"
    assert "PlayResX" in doc.metadata


def test_decode_utf32_le_and_be_bom():
    sample = "1\n00:00:01,000 --> 00:00:02,000\nHello UTF-32 世界\n"
    raw_le = sample.encode("utf-32-le")
    raw_le_bom = b"\xff\xfe\x00\x00" + raw_le
    text_le, enc_le = detect_subtitle_encoding(raw_le_bom)
    assert text_le == sample
    assert enc_le == "utf-32-le"
    assert decode_subtitle_text(raw_le_bom) == sample

    raw_be_bom = b"\x00\x00\xfe\xff" + sample.encode("utf-32-be")
    text_be, enc_be = detect_subtitle_encoding(raw_be_bom)
    assert text_be == sample
    assert enc_be == "utf-32-be"
    assert decode_subtitle_text(raw_be_bom) == sample


def test_decode_windows_1256_arabic():
    sample = (
        "1\n00:00:01,000 --> 00:00:03,000\n"
        "مرحبا بكم في هذا الفيلم الرائع\n\n"
        "2\n00:00:04,000 --> 00:00:06,000\n"
        "كيف حالك اليوم؟\n"
    )
    raw = sample.encode("cp1256")
    text, enc = detect_subtitle_encoding(raw)
    assert "مرحبا بكم" in text
    assert enc == "cp1256"
    assert decode_subtitle_text(raw) == sample


def test_decode_windows_1251_cyrillic():
    sample = (
        "1\n00:00:01,000 --> 00:00:03,000\n"
        "Привет, мир! Это тестовые субтитры.\n\n"
        "2\n00:00:04,000 --> 00:00:06,000\n"
        "Как дела сегодня?\n"
    )
    raw = sample.encode("cp1251")
    text, enc = detect_subtitle_encoding(raw)
    assert "Привет, мир!" in text
    assert enc == "cp1251"
    assert decode_subtitle_text(raw) == sample


def test_decode_shift_jis_japanese():
    sample = "こんにちは世界、字幕テストです。\n"
    raw = sample.encode("shift_jis")
    text = decode_subtitle_text(raw)
    assert "こんにちは世界" in text


def test_decode_explicit_encoding_override_and_strict_errors():
    arabic = "مرحبا بكم في هذا الفيلم\n"
    raw = arabic.encode("cp1256")
    assert decode_subtitle_text(raw, encoding="cp1256") == arabic
    assert decode_subtitle_text(raw, encoding="auto") == arabic

    # Explicit UTF-8 BOM stripping when encoding="utf-8" is chosen.
    bom_utf8 = b"\xef\xbb\xbfHello"
    assert decode_subtitle_text(bom_utf8, encoding="utf-8") == "Hello"

    # Strict decode must raise on invalid byte sequences when explicit.
    with pytest.raises(UnicodeDecodeError):
        decode_subtitle_text(raw, encoding="utf-8")

    with pytest.raises(LookupError):
        decode_subtitle_text(raw, encoding="nonexistent-encoding-xyz")


def test_decode_polish_cp1250_not_overridden_by_cp1252_tiebreaker():
    """Regression: cp1252 tie-breaker must not clobber genuinely superior cp1250 Polish text."""
    sample = (
        "1\n00:00:01,000 --> 00:00:03,000\n"
        "Cześć, jak się dzisiaj masz?\n\n"
        "2\n00:00:04,000 --> 00:00:06,000\n"
        "Wszystko w porządku, dziękuję bardzo.\n\n"
        "3\n00:00:07,000 --> 00:00:09,000\n"
        "Czy widziałeś już ten nowy film w kinie?\n\n"
        "4\n00:00:10,000 --> 00:00:12,000\n"
        "Tak, był naprawdę świetny i bardzo wzruszający.\n\n"
        "5\n00:00:13,000 --> 00:00:15,000\n"
        "Może pójdziemy jutro na kawę po pracy?\n"
    )
    raw = sample.encode("cp1250")
    text, enc = detect_subtitle_encoding(raw)
    assert enc == "cp1250"
    assert text == sample
    assert decode_subtitle_text(raw) == sample
