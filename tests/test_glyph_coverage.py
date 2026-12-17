"""Regression tests for the Pango glyph-coverage check.

The check used ``Pango.Coverage.NONE``, which only exists in older PyGObject
bindings (newer ones renamed the enum to ``Pango.CoverageLevel``), so opening
a file whose styles use an installed font crashed with:
``type object 'Coverage' has no attribute 'NONE'``.
"""

import pytest

from gsub.font_coverage import (
    COVERAGE_NONE,
    collect_glyph_coverage_issues,
)
from gsub.models import (
    ASSStyle,
    SubtitleDocument,
    SubtitleEntry,
    SubtitleFormat,
    TimeCode,
)


def _doc(styles, texts, style_name="Default"):
    doc = SubtitleDocument(format=SubtitleFormat.ASS)
    doc.styles = styles
    doc.entries = [
        SubtitleEntry(i + 1, TimeCode(0, 0, i, 0), TimeCode(0, 0, i + 2, 0), t,
                      style=style_name)
        for i, t in enumerate(texts)
    ]
    return doc


@pytest.mark.unit
def test_coverage_none_constant_resolves():
    # Must be the NONE coverage level (0) on old and new PyGObject alike.
    assert int(COVERAGE_NONE) == 0


@pytest.mark.unit
def test_installed_font_check_runs_without_raising():
    # Regression for the user-facing crash: an installed font with a non-Latin
    # sample (e.g. the Arabic Wistoria subs styled with "Adwaita Sans") must
    # not raise, whether or not glyphs are missing.
    doc = _doc(
        [ASSStyle(name="Default", fontname="Adwaita Sans", fontsize=26)],
        ["مرحبا بالعالم"],
    )
    issues = collect_glyph_coverage_issues(doc, installed_fonts=["Adwaita Sans"])
    assert isinstance(issues, list)
    for issue in issues:
        assert issue.code == "font.glyph_missing"


@pytest.mark.unit
def test_uninstalled_font_is_skipped():
    doc = _doc([ASSStyle(name="Default", fontname="No-Such-Font-XYZ")],
               ["hello"])
    assert collect_glyph_coverage_issues(
        doc, installed_fonts=["SomeOtherFont"]) == []


@pytest.mark.unit
def test_style_without_entries_is_skipped():
    doc = _doc([ASSStyle(name="Default", fontname="Adwaita Sans")], [])
    assert collect_glyph_coverage_issues(
        doc, installed_fonts=["Adwaita Sans"]) == []


@pytest.mark.unit
def test_override_blocks_stripped_before_sample_limit_and_none_style_fallback():
    # Even if override block length exceeds sample_limit, visible text after it is checked.
    big_block = "{\\pos(100,200)\\3c&H000000&\\an5}"
    doc = _doc(
        [ASSStyle(name="Default", fontname="Adwaita Sans", bold=True, italic=True)],
        [big_block + "Hello\\Nworld\\h!"],
        style_name=None,
    )
    issues = collect_glyph_coverage_issues(
        doc, installed_fonts=["Adwaita Sans"], sample_limit=20,
    )
    assert issues == []


@pytest.mark.unit
def test_bold_italic_and_inline_fn_override(monkeypatch):
    from gsub import font_coverage

    captured = []

    class _FakeCov:
        def get(self, cp):
            return 1 if cp != ord("龍") else font_coverage.COVERAGE_NONE

    class _FakeFontMap:
        def load_font(self, _ctx, desc):
            captured.append((desc.get_family(), desc.get_weight(), desc.get_style()))
            return type("F", (), {"get_coverage": lambda self, _l: _FakeCov()})()

    monkeypatch.setattr(font_coverage, "_fontmap_and_context", lambda: (_FakeFontMap(), None))
    doc = _doc(
        [ASSStyle(name="Default", fontname="Arial", bold=True, italic=True)],
        ["Hello {\\fnNoto Sans}龍{\\r} world"],
    )
    issues = collect_glyph_coverage_issues(doc, installed_fonts=["Arial", "Noto Sans"])
    assert any(f[0] == "Arial" and int(f[1]) >= 700 and int(f[2]) != 0 for f in captured)
    assert any(f[0] == "Noto Sans" for f in captured)
    assert len(issues) == 1
    assert "Noto Sans" in issues[0].message
    assert "龍" in issues[0].message


@pytest.mark.unit
def test_build_font_description_preserves_numeric_and_styled_family_names():
    from gsub.font_coverage import _build_font_description

    exo = _build_font_description("Exo 2", False, False)
    assert exo.get_family() == "Exo 2"
    assert exo.get_size() == 0

    noto_bold = _build_font_description("Noto Sans Bold", False, False)
    assert noto_bold.get_family() == "Noto Sans Bold"


@pytest.mark.unit
def test_iter_font_segments_handles_bare_b_i_p_and_reset_drawing():
    from gsub.font_coverage import _iter_font_segments

    base = ASSStyle(name="Default", fontname="Arial", bold=True, italic=True)
    styles = {"Default": base}

    segments = list(
        _iter_font_segments(
            r"{\b0\i0}plain{\b\i}restored{\p1}m 0 0 l 10 10{\p}after-p{\p1}m 0 0{\r}after-r",
            base,
            styles,
        )
    )
    assert segments == [
        ("Arial", False, False, "plain"),
        ("Arial", True, True, "restored"),
        ("Arial", True, True, "after-p"),
        ("Arial", True, True, "after-r"),
    ]
