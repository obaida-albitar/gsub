"""
Unit tests for the pure batch-operation logic in ``gsub.batch_logic``.

These do not require GTK/a display, so they run anywhere (including headless CI).
"""

from gsub.batch_logic import (
    apply_font_size,
    apply_resolution,
    apply_style_properties,
    assign_entry_style,
    batch_format_label,
    collect_style_font_sizes,
    common_resolution,
    compatible_batch_formats,
    compute_shared_styles,
    convert_document_format,
    count_clamped_entries,
    expand_output_name,
    expand_output_names,
    replace_extension_for_format,
)
from gsub.models import ASSStyle, SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode


def _ass_doc(styles, playres=None):
    doc = SubtitleDocument(format=SubtitleFormat.ASS)
    doc.styles = [ASSStyle(name=name, fontsize=size) for name, size in styles]
    if playres is not None:
        doc.metadata["PlayResX"] = str(playres[0])
        doc.metadata["PlayResY"] = str(playres[1])
    return doc


def _srt_doc():
    return SubtitleDocument(format=SubtitleFormat.SRT)


# --- compute_shared_styles -------------------------------------------------

def test_shared_styles_single_doc_returns_all():
    doc = _ass_doc([("Default", 20), ("Sign", 75), ("ED1-Romaji-L0", 69)])
    assert compute_shared_styles([doc]) == ["Default", "ED1-Romaji-L0", "Sign"]


def test_shared_styles_intersection_across_docs():
    a = _ass_doc([("Default", 20), ("Sign", 75), ("ED1-Romaji-L0", 69)])
    b = _ass_doc([("Default", 20), ("Sign", 75), ("ED1-English-L0", 69)])
    assert compute_shared_styles([a, b]) == ["Default", "Sign"]


def test_shared_styles_no_common_returns_empty():
    a = _ass_doc([("Default", 20)])
    b = _ass_doc([("Sign", 75)])
    assert compute_shared_styles([a, b]) == []


def test_shared_styles_ignores_srt():
    ass = _ass_doc([("Default", 20), ("Sign", 75)])
    srt = _srt_doc()
    assert compute_shared_styles([ass, srt]) == ["Default", "Sign"]


def test_shared_styles_empty_styles_returns_empty():
    assert compute_shared_styles([_ass_doc([])]) == []


def test_shared_styles_no_ass_docs_returns_empty():
    assert compute_shared_styles([_srt_doc()]) == []


# --- collect_style_font_sizes ---------------------------------------------

def test_font_sizes_consistent():
    a = _ass_doc([("Default", 20), ("Sign", 40)])
    b = _ass_doc([("Default", 20), ("Sign", 40)])
    sizes = collect_style_font_sizes([a, b])
    assert sizes == {"Default": 20, "Sign": 40}


def test_font_sizes_inconsistent_is_none():
    a = _ass_doc([("Default", 20)])
    b = _ass_doc([("Default", 30)])
    sizes = collect_style_font_sizes([a, b])
    assert sizes["Default"] is None


# --- common_resolution ------------------------------------------------------

def test_common_resolution_agreement():
    a = _ass_doc([], playres=(1920, 1080))
    b = _ass_doc([], playres=(1920, 1080))
    assert common_resolution([a, b]) == (1920, 1080)


def test_common_resolution_disagreement():
    a = _ass_doc([], playres=(1920, 1080))
    b = _ass_doc([], playres=(1280, 720))
    assert common_resolution([a, b]) == (None, None)


def test_common_resolution_missing_metadata():
    a = _ass_doc([])
    b = _ass_doc([])
    assert common_resolution([a, b]) == (None, None)


def test_common_resolution_non_numeric_metadata():
    doc = _ass_doc([])
    doc.metadata["PlayResX"] = "not-a-number"
    doc.metadata["PlayResY"] = "1080"
    assert common_resolution([doc]) == (None, None)


def test_common_resolution_ignores_srt():
    assert common_resolution([_srt_doc()]) == (None, None)


def test_common_resolution_requires_all_ass_docs_and_accepts_decimal_playres():
    # If one ASS doc has PlayRes and another ASS doc lacks it, there is no common resolution
    with_res = _ass_doc([], playres=(1920, 1080))
    without_res = _ass_doc([])
    assert common_resolution([with_res, without_res]) == (None, None)

    # Decimal PlayRes values are parsed and rounded cleanly
    dec_a = _ass_doc([])
    dec_a.metadata["PlayResX"] = "1920.0"
    dec_a.metadata["PlayResY"] = "1080.0"
    dec_b = _ass_doc([], playres=(1920, 1080))
    assert common_resolution([dec_a, dec_b]) == (1920, 1080)


# --- apply_font_size --------------------------------------------------------

def test_apply_font_size_updates_matching_style():
    doc = _ass_doc([("Default", 20), ("Sign", 75)])
    assert apply_font_size(doc, 50, "Sign") is True
    assert doc.styles[1].fontsize == 50
    assert doc.styles[0].fontsize == 20


def test_apply_font_size_missing_style_noop():
    doc = _ass_doc([("Default", 20)])
    assert apply_font_size(doc, 50, "Nope") is False
    assert doc.styles[0].fontsize == 20


def test_apply_font_size_skips_srt():
    doc = _srt_doc()
    assert apply_font_size(doc, 50, "Default") is False


# --- apply_style_properties --------------------------------------------------

def test_apply_style_properties_updates_matching_styles():
    doc = _ass_doc([("Default", 20), ("Sign", 75), ("ED", 60)])
    assert apply_style_properties(doc, ["Default", "Sign"], {
        "fontsize": 33,
        "bold": True,
        "primary_color": "&H0000FF00",
    }) is True
    for idx in (0, 1):
        assert doc.styles[idx].fontsize == 33
        assert doc.styles[idx].bold is True
        assert doc.styles[idx].primary_color == "&H0000FF00"
    # The untargeted style is untouched
    assert doc.styles[2].fontsize == 60
    assert doc.styles[2].bold is False


def test_apply_style_properties_skips_srt():
    doc = _srt_doc()
    doc.styles = [ASSStyle(name="Default", fontsize=20)]
    assert apply_style_properties(doc, ["Default"], {"fontsize": 50}) is False
    assert doc.styles[0].fontsize == 20


def test_apply_style_properties_missing_style_noop():
    doc = _ass_doc([("Default", 20)])
    assert apply_style_properties(doc, ["Nope"], {"fontsize": 50}) is False
    assert doc.styles[0].fontsize == 20


def test_apply_style_properties_ignores_unknown_fields():
    doc = _ass_doc([("Default", 20)])
    assert apply_style_properties(doc, ["Default"], {"bogus": 1, "fontsize": 40}) is True
    assert doc.styles[0].fontsize == 40
    assert not hasattr(doc.styles[0], "bogus")


def test_apply_style_properties_cannot_rename():
    doc = _ass_doc([("Default", 20)])
    assert apply_style_properties(doc, ["Default"], {"name": "Hijacked"}) is False
    assert doc.styles[0].name == "Default"


def test_apply_font_size_delegation_regression():
    doc = _ass_doc([("Default", 20), ("Sign", 75)])
    assert apply_font_size(doc, 50, "Sign") is True
    assert doc.styles[1].fontsize == 50
    assert doc.styles[0].fontsize == 20
    assert apply_font_size(doc, 50, "Nope") is False
    assert apply_font_size(doc, 50, None) is False
    assert apply_font_size(doc, 50, "") is False


# --- apply_resolution --------------------------------------------------------

def test_apply_resolution_sets_metadata():
    doc = _ass_doc([])
    assert apply_resolution(doc, 1280, 720) is True
    assert doc.metadata["PlayResX"] == "1280"
    assert doc.metadata["PlayResY"] == "720"


def test_apply_resolution_skips_srt():
    doc = _srt_doc()
    assert apply_resolution(doc, 1280, 720) is False
    assert "PlayResX" not in doc.metadata


# --- end-to-end via parsed file (regression for intersection bug) -----------

def test_shared_styles_from_parsed_ass(sample_ass_content):
    from gsub.parsers import ASSParser

    doc = ASSParser.parse(sample_ass_content)
    # The sample has a single Default style -> intersection yields it.
    assert compute_shared_styles([doc]) == ["Default"]


# --- batch-save naming pattern ----------------------------------------------

def test_expand_output_name_placeholder():
    assert expand_output_name("{name}_fixed", "ep01.srt") == "ep01_fixed.srt"


def test_expand_output_name_default_and_empty_keep_original():
    assert expand_output_name("{name}", "ep01.srt") == "ep01.srt"
    assert expand_output_name("", "ep01.ass") == "ep01.ass"
    assert expand_output_name("   ", "ep01.ass") == "ep01.ass"


def test_expand_output_name_multiple_placeholders_and_prefix():
    assert expand_output_name("sub-{name}-{name}", "ep01.srt") == "sub-ep01-ep01.srt"


def test_expand_output_name_keeps_extension_per_file():
    assert expand_output_name("{name}_v2", "movie.ass") == "movie_v2.ass"


def test_expand_output_name_sanitizes_separators():
    assert expand_output_name("../{name}", "ep01.srt") == ".._ep01.srt"
    assert expand_output_name("{name}/deep", "ep01.srt") == "ep01_deep.srt"


def test_expand_output_names_plain_pattern_is_numbered_base_name():
    names = expand_output_names("show S01E", ["ep01.srt", "ep02.srt"])
    assert names == ["show S01E01.srt", "show S01E02.srt"]


def test_expand_output_names_trailing_space_separates_number():
    names = expand_output_names("show ", ["ep01.srt", "ep02.srt"])
    assert names == ["show 01.srt", "show 02.srt"]


def test_expand_output_names_numbering_width_grows_with_batch():
    files = [f"ep{i}.srt" for i in range(12)]
    names = expand_output_names("batch", files)
    assert names[0] == "batch01.srt"
    assert names[9] == "batch10.srt"
    assert names[-1] == "batch12.srt"

    wide = expand_output_names("batch", [f"ep{i}.srt" for i in range(100)])
    assert wide[0] == "batch001.srt"
    assert wide[-1] == "batch100.srt"


def test_expand_output_names_keeps_each_files_extension():
    names = expand_output_names("set", ["movie.ass", "trailer.ass"])
    assert names == ["set01.ass", "set02.ass"]


def test_expand_output_names_with_placeholder_substitutes():
    names = expand_output_names("{name}_fixed", ["ep01.srt", "ep02.srt"])
    assert names == ["ep01_fixed.srt", "ep02_fixed.srt"]


def test_expand_output_names_empty_keeps_originals():
    names = expand_output_names("", ["ep01.srt", "ep02.ass"])
    assert names == ["ep01.srt", "ep02.ass"]


def test_expand_output_names_sanitizes_base_name():
    names = expand_output_names("a/b", ["ep01.srt"])
    assert names == ["a_b01.srt"]


def test_combined_ass_ssa_helpers_and_conversion():
    ass = _ass_doc([("Default", 20)])
    ssa = SubtitleDocument(format=SubtitleFormat.SSA, styles=[ASSStyle(name="Default", fontsize=22)])
    srt = _srt_doc()
    assert compatible_batch_formats(SubtitleFormat.ASS, SubtitleFormat.SSA) is True
    assert compatible_batch_formats(SubtitleFormat.ASS, SubtitleFormat.SRT) is False
    assert batch_format_label([ass, ssa]) == "ASS/SSA"
    assert batch_format_label([ass]) == "ASS"
    assert batch_format_label([srt]) == "SRT"

    ass.entries = [
        SubtitleEntry(1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 2, 0), "Hi", style="Default"),
        SubtitleEntry(2, TimeCode(0, 0, 0, 200), TimeCode(0, 0, 1, 0), "Two", style="Other"),
    ]
    assert assign_entry_style(ass, "Title") is True
    assert all(e.style == "Title" for e in ass.entries)
    assert count_clamped_entries(ass, -500) == 1
    converted = convert_document_format(ass, SubtitleFormat.SRT)
    assert converted.format == SubtitleFormat.SRT
    assert len(converted.entries) == 2


def test_replace_extension_for_format_and_expand_output_names_with_formats():
    assert replace_extension_for_format("/tmp/ep01.ass", SubtitleFormat.SRT) == "/tmp/ep01.srt"
    assert replace_extension_for_format("/tmp/ep01.srt", SubtitleFormat.ASS) == "/tmp/ep01.ass"
    assert replace_extension_for_format("/tmp/ep01.ass", SubtitleFormat.SSA) == "/tmp/ep01.ssa"
    assert replace_extension_for_format("/tmp/ep01.srt", SubtitleFormat.VTT) == "/tmp/ep01.vtt"
    assert replace_extension_for_format("ep01", SubtitleFormat.VTT) == "ep01.vtt"
    assert replace_extension_for_format(None, SubtitleFormat.SRT) is None

    fmts = [SubtitleFormat.SRT, SubtitleFormat.VTT]
    assert expand_output_names("", ["ep01.ass", "ep02.ass"], formats=fmts) == [
        "ep01.srt",
        "ep02.vtt",
    ]
    assert expand_output_names("{name}_conv", ["ep01.ass", "ep02.ass"], formats=fmts) == [
        "ep01_conv.srt",
        "ep02_conv.vtt",
    ]
    assert expand_output_names("show ", ["ep01.ass", "ep02.ass"], formats=fmts) == [
        "show 01.srt",
        "show 02.vtt",
    ]
