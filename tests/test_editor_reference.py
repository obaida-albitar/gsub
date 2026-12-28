"""Tests for EditorPanel's read-only Original Reference card.

Covers visibility lifecycle, ASS override stripping and \\N/\\n/\\h display
formatting, RTL/LTR BiDi direction detection, status pills and error tooltips,
cue action signals and busy gating, headless clipboard copy safety, and CSS
validity.
"""

from pathlib import Path
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from gsub.models import SubtitleEntry, SubtitleFormat, TimeCode
from gsub.resources import (
    RESOURCE_BASE_PATH,
    install_style_provider,
    register_resources,
)

try:
    from gi.repository import Adw, Gdk, Gio, GLib, Gtk

    register_resources()
    try:
        Gtk.init()
        Adw.init()
    except Exception:
        pass
    _HAS_DISPLAY = Gdk.Display.get_default() is not None
except Exception:  # pragma: no cover - environment without GTK
    _HAS_DISPLAY = False

_NEEDS_DISPLAY = pytest.mark.skipif(
    not _HAS_DISPLAY, reason="no display available for GTK widget tests"
)


def _entry(text="Hello", start_ms=1_000, end_ms=3_000, **kwargs):
    return SubtitleEntry(
        index=1,
        start_time=TimeCode.from_milliseconds(start_ms),
        end_time=TimeCode.from_milliseconds(end_ms),
        text=text,
        **kwargs,
    )


def _panel(fmt=SubtitleFormat.SRT, styles=None):
    from gsub.widgets.editor_panel import EditorPanel

    window = Gtk.Window()
    panel = EditorPanel()
    window.set_child(panel)
    panel.set_document_context(fmt, styles or ["Default"])
    return panel


def _wait_gtk_ms(ms: int = 150) -> None:
    """Run the GLib main loop briefly so GTK4 layout/activation timeouts fire."""
    loop = GLib.MainLoop()
    GLib.timeout_add(ms, loop.quit)
    loop.run()


@pytest.mark.integration
@_NEEDS_DISPLAY
class TestReferenceCardLifecycle:
    def test_hidden_by_default_and_template_properties(self):
        panel = _panel()

        assert panel.reference_card.get_visible() is False
        assert panel.reference_status_pill.get_visible() is False
        assert panel.get_reference_text() is None
        assert panel.reference_card.has_css_class("card")
        assert panel.reference_card.has_css_class("reference-text-card")
        assert isinstance(panel.reference_scroll, Gtk.ScrolledWindow)
        assert panel.reference_scroll.get_policy() == (
            Gtk.PolicyType.NEVER,
            Gtk.PolicyType.AUTOMATIC,
        )
        assert panel.reference_scroll.get_propagate_natural_height() is True
        assert panel.reference_scroll.get_max_content_height() == 150
        assert panel.reference_text_label.is_ancestor(panel.reference_scroll)
        assert panel.reference_text_label.get_selectable() is True
        assert panel.reference_text_label.get_wrap() is True
        assert panel.reference_text_label.get_xalign() == 0.0
        assert panel.reference_text_label.get_yalign() == 0.0
        assert panel.reference_text_label.has_css_class("reference-text-body")
        outer_viewport = panel.get_first_child().get_child()
        assert isinstance(outer_viewport, Gtk.Viewport)
        assert outer_viewport.get_vscroll_policy() == Gtk.ScrollablePolicy.NATURAL
        for btn in (
            panel.ref_copy_btn,
            panel.ref_translate_btn,
            panel.ref_revert_btn,
            panel.ref_close_btn,
        ):
            assert btn.get_focus_on_click() is False
            assert btn.has_css_class("flat")
        assert panel.ref_translate_btn.get_icon_name() == "gsub-translate-symbolic"
        assert panel.ref_close_btn.get_icon_name() == "window-close-symbolic"
        assert panel.ref_close_btn.get_tooltip_text() == "Hide Original Reference"

    def test_reference_action_buttons_have_accessibility_labels(self):
        panel = _panel()

        expected = {
            "ref_copy_btn": "Copy Original Text",
            "ref_translate_btn": "Translate This Subtitle",
            "ref_revert_btn": "Revert to Original",
            "ref_close_btn": "Hide Original Reference",
        }

        for widget_id, expected_label in expected.items():
            btn = getattr(panel, widget_id)
            assert btn.get_tooltip_text() == expected_label
            assert Gtk.test_accessible_has_property(
                btn, Gtk.AccessibleProperty.LABEL
            ) is True

        # Verify the compiled editor-panel.ui template in GResource declares
        # matching translatable accessibility labels for each icon-only button.
        raw_ui = Gio.resources_lookup_data(
            f"{RESOURCE_BASE_PATH}/editor-panel.ui",
            Gio.ResourceLookupFlags.NONE,
        ).get_data()
        root = ET.fromstring(raw_ui.decode("utf-8"))
        for widget_id, expected_label in expected.items():
            obj = root.find(f".//object[@id='{widget_id}']")
            assert obj is not None, f"Missing {widget_id} in compiled editor-panel.ui"
            acc_label = obj.find("./accessibility/property[@name='label']")
            assert acc_label is not None, f"Missing accessibility label on {widget_id}"
            assert acc_label.text == expected_label
            assert acc_label.attrib.get("translatable") == "yes"

    def test_show_update_and_clear_reference(self):
        panel = _panel()

        panel.set_reference_text("Original line")
        assert panel.reference_card.get_visible() is True
        assert panel.get_reference_text() == "Original line"
        assert panel.reference_text_label.get_text() == "Original line"
        assert panel.reference_text_label.has_css_class("dim-label") is False
        assert panel.reference_title.get_text() == "Original Reference"

        # Custom title is applied and resets to default when omitted.
        panel.set_reference_text("Updated line", title="English Reference")
        assert panel.reference_title.get_text() == "English Reference"
        assert panel.reference_text_label.get_text() == "Updated line"

        panel.set_reference_text("Back to default title")
        assert panel.reference_title.get_text() == "Original Reference"

        # clear_reference hides card and clears state.
        panel.clear_reference()
        assert panel.reference_card.get_visible() is False
        assert panel.get_reference_text() is None
        assert panel.reference_text_label.get_text() == ""
        assert panel.reference_status_pill.get_visible() is False

    def test_empty_string_shows_dim_placeholder(self):
        panel = _panel()

        panel.set_reference_text("")
        assert panel.reference_card.get_visible() is True
        assert panel.get_reference_text() == ""
        assert panel.reference_text_label.get_text() == "(Empty)"
        assert panel.reference_text_label.has_css_class("dim-label") is True
        assert (
            panel.reference_text_label.get_direction()
            == Gtk.Widget.get_default_direction()
        )
        assert panel.ref_copy_btn.get_sensitive() is False

        # Providing real text clears the dim placeholder class.
        panel.set_reference_text("Non-empty")
        assert panel.reference_text_label.get_text() == "Non-empty"
        assert panel.reference_text_label.has_css_class("dim-label") is False
        assert panel.ref_copy_btn.get_sensitive() is True

    def test_clear_and_multi_selection_do_not_leak_reference(self):
        panel = _panel(SubtitleFormat.ASS, ["Default"])
        e1 = _entry(text="One")
        e2 = _entry(text="Two")
        panel.set_entry(e1, 0)
        panel.set_reference_text("Original one", status="Translated", status_css="translated")
        assert panel.reference_card.get_visible() is True

        # Multi-selection clears reference card cleanly.
        panel.set_multi_entries([e1, e2], [0, 1])
        assert panel.reference_card.get_visible() is False
        assert panel.get_reference_text() is None
        assert panel.reference_status_pill.get_visible() is False

        # Single-entry clear() also clears reference card cleanly.
        panel.set_entry(e1, 0)
        panel.set_reference_text("Original again")
        assert panel.reference_card.get_visible() is True
        panel.clear()
        assert panel.reference_card.get_visible() is False
        assert panel.get_reference_text() is None


@pytest.mark.integration
@_NEEDS_DISPLAY
class TestReferenceDisplayFormatting:
    def test_ass_strips_override_blocks_and_converts_newlines(self):
        panel = _panel(SubtitleFormat.ASS, ["Default"])
        raw = r"{\an8\i1}First line\N{\b1}Second line{\b0}\nThird\hline"

        panel.set_reference_text(raw)

        assert panel.get_reference_text() == raw
        assert panel.reference_text_label.get_text() == (
            "First line\nSecond line\nThird\u00a0line"
        )

    def test_ssa_also_strips_override_blocks_and_newlines(self):
        panel = _panel(SubtitleFormat.SSA, ["Default"])
        raw = r"{\i1}Line A\NLine B{\i0}"

        panel.set_reference_text(raw)

        assert panel.get_reference_text() == raw
        assert panel.reference_text_label.get_text() == "Line A\nLine B"

    def test_ass_tag_only_cue_shows_empty_placeholder_but_preserves_raw(self):
        panel = _panel(SubtitleFormat.ASS, ["Default"])
        raw = r"{\pos(100,200)\b1}"

        panel.set_reference_text(raw)

        assert panel.get_reference_text() == raw
        assert panel.reference_text_label.get_text() == "(Empty)"
        assert panel.reference_text_label.has_css_class("dim-label") is True
        assert panel.ref_copy_btn.get_sensitive() is True

    def test_srt_keeps_braces_and_escapes_markup_safely(self, capfd):
        panel = _panel(SubtitleFormat.SRT)
        capfd.readouterr()
        raw = "<b>Tom & Jerry</b> {literal}\nLine 2"

        panel.set_reference_text(raw)
        err = capfd.readouterr().err

        assert panel.reference_text_label.get_use_markup() is False
        assert panel.reference_text_label.get_text() == raw
        assert "Failed to set text" not in err

    def test_format_switch_refreshes_active_reference_display(self):
        panel = _panel(SubtitleFormat.SRT)
        raw = r"{\i1}Hello\NWorld{\i0}"
        panel.set_reference_text(raw)
        assert panel.reference_text_label.get_text() == raw

        panel.set_document_context(SubtitleFormat.ASS, ["Default"])
        assert panel.reference_text_label.get_text() == "Hello\nWorld"


@pytest.mark.integration
@_NEEDS_DISPLAY
class TestReferenceBidiDirection:
    def test_arabic_and_hebrew_set_rtl_direction(self):
        panel = _panel(SubtitleFormat.SRT)

        panel.set_reference_text("مرحبا بالعالم!")
        assert panel.reference_text_label.get_direction() == Gtk.TextDirection.RTL

        panel.set_reference_text("שלום עולם!")
        assert panel.reference_text_label.get_direction() == Gtk.TextDirection.RTL

        panel.set_reference_text("<i>مرحبا بالعالم</i>")
        assert panel.reference_text_label.get_direction() == Gtk.TextDirection.RTL

    def test_ass_tagged_arabic_sets_rtl_direction(self):
        panel = _panel(SubtitleFormat.ASS, ["Default"])

        panel.set_reference_text(r"{\an8\b1}مرحبا\Nبالعالم{\b0}")
        assert panel.reference_text_label.get_text() == "مرحبا\nبالعالم"
        assert panel.reference_text_label.get_direction() == Gtk.TextDirection.RTL

    def test_ltr_neutral_and_clear_reset_direction(self):
        panel = _panel(SubtitleFormat.SRT)
        default_dir = Gtk.Widget.get_default_direction()

        panel.set_reference_text("Hello world")
        assert panel.reference_text_label.get_direction() == Gtk.TextDirection.LTR

        panel.set_reference_text("12345...")
        assert panel.reference_text_label.get_direction() == default_dir

        panel.set_reference_text("مرحبا")
        assert panel.reference_text_label.get_direction() == Gtk.TextDirection.RTL
        panel.clear_reference()
        assert panel.reference_text_label.get_direction() == default_dir


@pytest.mark.integration
@_NEEDS_DISPLAY
class TestReferenceStatusPill:
    def test_status_pill_text_css_switching_and_error_tooltip(self):
        panel = _panel()
        pill = panel.reference_status_pill

        panel.set_reference_text("Hello")
        assert pill.get_visible() is False
        for cls in ("translated", "edited", "failed", "skipped"):
            assert pill.has_css_class(cls) is False

        # Translated state.
        panel.set_reference_text("Hello", status="Translated", status_css="translated")
        assert pill.get_visible() is True
        assert pill.get_text() == "Translated"
        assert pill.has_css_class("translated") is True
        assert pill.has_css_class("failed") is False
        assert pill.get_tooltip_text() is None

        # Switch to Edited: removes previous "translated" class.
        panel.set_reference_text("Hello", status="Edited", status_css="edited")
        assert pill.get_text() == "Edited"
        assert pill.has_css_class("translated") is False
        assert pill.has_css_class("edited") is True

        # Switch to Failed with error tooltip.
        panel.set_reference_text(
            "Hello",
            status="Failed",
            status_css="failed",
            error_message="HTTP 429: Rate limit exceeded",
        )
        assert pill.get_text() == "Failed"
        assert pill.has_css_class("edited") is False
        assert pill.has_css_class("failed") is True
        assert pill.get_tooltip_text() == "HTTP 429: Rate limit exceeded"

        # Switch to Skipped with reason tooltip.
        panel.set_reference_text(
            "Hello",
            status="Skipped",
            status_css="skipped",
            error_message="Comment line",
        )
        assert pill.get_text() == "Skipped"
        assert pill.has_css_class("failed") is False
        assert pill.has_css_class("skipped") is True
        assert pill.get_tooltip_text() == "Comment line"

        # Clearing error_message clears tooltip; clearing status hides pill and removes CSS.
        panel.set_reference_text("Hello", status="Translated", status_css="translated")
        assert pill.get_tooltip_text() is None
        assert pill.has_css_class("skipped") is False
        assert pill.has_css_class("translated") is True

        panel.set_reference_text("Hello", status=None)
        assert pill.get_visible() is False
        assert pill.has_css_class("translated") is False
        assert pill.get_tooltip_text() is None


@pytest.mark.integration
@_NEEDS_DISPLAY
class TestReferenceSignalsAndBusy:
    def test_translate_and_revert_signals_and_permissions(self):
        panel = _panel()
        panel.set_entry(_entry(text="Translated"), 0)

        translate_calls = []
        revert_calls = []
        panel.connect("translate-cue-requested", lambda _w: translate_calls.append(True))
        panel.connect("revert-cue-requested", lambda _w: revert_calls.append(True))

        panel.set_reference_text("Original", can_translate=True, can_revert=True)
        assert panel.ref_translate_btn.get_sensitive() is True
        assert panel.ref_revert_btn.get_sensitive() is True

        panel.ref_translate_btn.emit("clicked")
        panel.ref_revert_btn.emit("clicked")
        assert len(translate_calls) == 1
        assert len(revert_calls) == 1

        # Respect can_translate / can_revert flags.
        panel.set_reference_text("Original", can_translate=False, can_revert=False)
        assert panel.ref_translate_btn.get_sensitive() is False
        assert panel.ref_revert_btn.get_sensitive() is False
        panel.ref_translate_btn.emit("clicked")
        panel.ref_revert_btn.emit("clicked")
        assert len(translate_calls) == 1
        assert len(revert_calls) == 1

    def test_set_reference_busy_disables_actions_and_restores_permissions(self):
        panel = _panel()
        panel.set_entry(_entry(text="Translated"), 0)

        translate_calls = []
        revert_calls = []
        panel.connect("translate-cue-requested", lambda _w: translate_calls.append(True))
        panel.connect("revert-cue-requested", lambda _w: revert_calls.append(True))

        panel.set_reference_text("Original", can_translate=True, can_revert=True)
        panel.set_reference_busy(True)
        assert panel.ref_translate_btn.get_sensitive() is False
        assert panel.ref_revert_btn.get_sensitive() is False
        assert panel.ref_copy_btn.get_sensitive() is True

        panel.ref_translate_btn.emit("clicked")
        panel.ref_revert_btn.emit("clicked")
        assert translate_calls == []
        assert revert_calls == []

        # Updating cue while busy keeps buttons disabled, then unbusy restores exact flags.
        panel.set_reference_text("Cue 2", can_translate=True, can_revert=False)
        assert panel.ref_translate_btn.get_sensitive() is False
        assert panel.ref_revert_btn.get_sensitive() is False

        panel.set_reference_busy(False)
        assert panel.ref_translate_btn.get_sensitive() is True
        assert panel.ref_revert_btn.get_sensitive() is False

        panel.ref_translate_btn.emit("clicked")
        panel.ref_revert_btn.emit("clicked")
        assert len(translate_calls) == 1
        assert revert_calls == []

    def test_close_button_always_enabled_and_emits_signal(self):
        panel = _panel()
        panel.set_entry(_entry(text="Translated"), 0)

        close_calls = []
        panel.connect("close-reference-requested", lambda _w: close_calls.append(True))

        panel.set_reference_text("Original", can_translate=True, can_revert=True)
        assert panel.ref_close_btn.get_sensitive() is True
        panel.ref_close_btn.emit("clicked")
        assert len(close_calls) == 1

        # Close button stays enabled even when translate and revert are disabled.
        panel.set_reference_text("Original", can_translate=False, can_revert=False)
        assert panel.ref_translate_btn.get_sensitive() is False
        assert panel.ref_revert_btn.get_sensitive() is False
        assert panel.ref_close_btn.get_sensitive() is True
        panel.ref_close_btn.emit("clicked")
        assert len(close_calls) == 2

        # Close button stays enabled even while a translation run is busy.
        panel.set_reference_busy(True)
        assert panel.ref_close_btn.get_sensitive() is True
        panel.ref_close_btn.emit("clicked")
        assert len(close_calls) == 3

    def test_close_button_real_gtk4_activation_and_hit_test(self):
        from gsub.widgets.editor_panel import EditorPanel

        install_style_provider()
        window = Gtk.Window(default_width=520, default_height=700)
        panel = EditorPanel()
        window.set_child(panel)
        panel.set_document_context(SubtitleFormat.SRT, ["Default"])
        panel.set_entry(_entry(text="Translated"), 0)
        panel.set_reference_text("Original")

        close_calls = []
        panel.connect("close-reference-requested", lambda _w: close_calls.append(True))

        try:
            window.present()
            _wait_gtk_ms(150)

            assert panel.reference_card.get_mapped() is True
            assert panel.ref_close_btn.get_mapped() is True
            assert panel.ref_close_btn.get_width() > 0
            assert panel.ref_close_btn.get_height() > 0

            # Real GTK4 widget hit-test at the close button's center confirms it
            # is not obscured by any overlapping widget.
            from gi.repository import Graphene

            center = Graphene.Point()
            center.x = panel.ref_close_btn.get_width() / 2.0
            center.y = panel.ref_close_btn.get_height() / 2.0
            ok, win_pt = panel.ref_close_btn.compute_point(window, center)
            assert ok is True
            hit = window.pick(win_pt.x, win_pt.y, Gtk.PickFlags.DEFAULT)
            assert hit is not None
            assert hit is panel.ref_close_btn or hit.is_ancestor(panel.ref_close_btn)

            # Real GTK4 button activate() triggers the async press animation
            # (~250ms) and emits clicked -> on_ref_close -> close-reference-requested.
            assert panel.ref_close_btn.activate() is True
            _wait_gtk_ms(350)
            assert len(close_calls) == 1

            # Direct clicked signal also fires reliably.
            panel.ref_close_btn.emit("clicked")
            assert len(close_calls) == 2
        finally:
            window.close()

    def test_translate_symbolic_icon_is_bundled_and_resolvable(self):
        import xml.etree.ElementTree as ET

        from gi.repository import Gio
        from gsub.resources import RESOURCE_BASE_PATH, install_icons

        install_icons()
        theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
        assert theme.has_icon("gsub-translate-symbolic")
        paintable = theme.lookup_icon(
            "gsub-translate-symbolic",
            None,
            16,
            1,
            Gtk.TextDirection.LTR,
            Gtk.IconLookupFlags.NONE,
        )
        assert paintable is not None
        gfile = paintable.get_file()
        assert gfile is not None
        assert "gsub-translate-symbolic.svg" in (gfile.get_uri() or "")

        raw = Gio.resources_lookup_data(
            f"{RESOURCE_BASE_PATH}/icons/scalable/actions/gsub-translate-symbolic.svg",
            Gio.ResourceLookupFlags.NONE,
        ).get_data()
        root = ET.fromstring(raw.decode("utf-8"))
        assert root.attrib.get("viewBox") == "0 0 16 16"
        assert "#2e3436" in raw.decode("utf-8")


@pytest.mark.integration
@_NEEDS_DISPLAY
class TestReferenceHeightClamping:
    def test_measure_clamps_long_multiline_and_keeps_short_compact(self):
        install_style_provider()
        panel = _panel(SubtitleFormat.SRT)
        panel.set_entry(_entry(text="Target"), 0)

        # Short 1-line text stays compact (propagates natural height, does NOT
        # force 150px empty space).
        panel.set_reference_text("Hello world")
        card_min_1, card_nat_1, _, _ = panel.reference_card.measure(
            Gtk.Orientation.VERTICAL, 400
        )
        scroll_min_1, scroll_nat_1, _, _ = panel.reference_scroll.measure(
            Gtk.Orientation.VERTICAL, 400
        )
        assert scroll_nat_1 < 100
        assert card_nat_1 < 140
        assert card_min_1 <= card_nat_1
        assert scroll_min_1 <= scroll_nat_1

        # 2-line text grows naturally while staying compact under the 150px cap.
        panel.set_reference_text("First line\nSecond line")
        _card_min_2, card_nat_2, _, _ = panel.reference_card.measure(
            Gtk.Orientation.VERTICAL, 400
        )
        _scroll_min_2, scroll_nat_2, _, _ = panel.reference_scroll.measure(
            Gtk.Orientation.VERTICAL, 400
        )
        assert scroll_nat_1 < scroll_nat_2 < 150
        assert card_nat_1 < card_nat_2 < 170

        # Long 20-line text has tall underlying label content (>300px) but the
        # ScrolledWindow clamps to max-content-height=150 so reference_card stays
        # well under 220px (instead of ~580px).
        long_text = "\n".join(f"Line {i}" for i in range(20))
        panel.set_reference_text(long_text)
        _lbl_min, lbl_nat, _, _ = panel.reference_text_label.measure(
            Gtk.Orientation.VERTICAL, 400
        )
        _scroll_min_20, scroll_nat_20, _, _ = panel.reference_scroll.measure(
            Gtk.Orientation.VERTICAL, 400
        )
        _card_min_20, card_nat_20, _, _ = panel.reference_card.measure(
            Gtk.Orientation.VERTICAL, 400
        )
        assert lbl_nat > 300
        assert scroll_nat_20 == 150
        assert card_nat_20 < 220
        assert card_nat_20 > card_nat_2

        # Long single-paragraph wrapped text is also clamped identically.
        panel.set_reference_text(" ".join(["Subtitle"] * 120))
        _w_lbl_min, w_lbl_nat, _, _ = panel.reference_text_label.measure(
            Gtk.Orientation.VERTICAL, 400
        )
        _w_scroll_min, w_scroll_nat, _, _ = panel.reference_scroll.measure(
            Gtk.Orientation.VERTICAL, 400
        )
        _w_card_min, w_card_nat, _, _ = panel.reference_card.measure(
            Gtk.Orientation.VERTICAL, 400
        )
        assert w_lbl_nat > 300
        assert w_scroll_nat == 150
        assert w_card_nat < 220

        # RTL multiline text keeps RTL direction and respects the same height cap.
        rtl_long = "\n".join(f"السطر رقم {i}" for i in range(20))
        panel.set_reference_text(rtl_long)
        assert panel.reference_text_label.get_direction() == Gtk.TextDirection.RTL
        _rtl_s_min, rtl_s_nat, _, _ = panel.reference_scroll.measure(
            Gtk.Orientation.VERTICAL, 400
        )
        _rtl_c_min, rtl_c_nat, _, _ = panel.reference_card.measure(
            Gtk.Orientation.VERTICAL, 400
        )
        assert rtl_s_nat == 150
        assert rtl_c_nat < 220

    def test_live_layout_allocates_natural_height_and_resets_scroll_on_cue_change(self):
        from gsub.widgets.editor_panel import EditorPanel

        install_style_provider()
        window = Gtk.Window(default_width=520, default_height=700)
        panel = EditorPanel()
        window.set_child(panel)
        panel.set_document_context(SubtitleFormat.SRT, ["Default"])
        panel.set_entry(_entry(text="Target"), 0)

        try:
            window.present()
            _wait_gtk_ms(150)

            # 2-line text allocates its full natural height without forcing scroll.
            panel.set_reference_text("Line 1\nLine 2")
            _wait_gtk_ms(120)
            _s_min_2, s_nat_2, _, _ = panel.reference_scroll.measure(
                Gtk.Orientation.VERTICAL, panel.reference_scroll.get_width() or 400
            )
            assert panel.reference_scroll.get_height() == s_nat_2
            vadj = panel.reference_scroll.get_vadjustment()
            assert vadj.get_upper() <= vadj.get_page_size() + 1.0

            # 20-line text allocates the full 150px cap (not squashed to scrollbar
            # minimum) and becomes scrollable while keeping reference_card compact.
            long_a = "\n".join(f"Line {i}" for i in range(20))
            panel.set_reference_text(long_a)
            _wait_gtk_ms(120)
            assert panel.reference_scroll.get_height() == 150
            assert panel.reference_card.get_height() < 220
            assert vadj.get_upper() > vadj.get_page_size()

            # Status-only update on the same cue preserves scroll offset;
            # switching to a different cue or clearing resets scroll to top.
            vadj.set_value(80.0)
            assert vadj.get_value() == pytest.approx(80.0)

            panel.set_reference_text(long_a, status="Edited", status_css="edited")
            assert vadj.get_value() == pytest.approx(80.0)

            panel.set_reference_text("\n".join(f"Other {i}" for i in range(20)))
            assert vadj.get_value() == pytest.approx(0.0)

            vadj.set_value(60.0)
            panel.clear_reference()
            assert vadj.get_value() == pytest.approx(0.0)
        finally:
            window.close()


@pytest.mark.integration
@_NEEDS_DISPLAY
class TestReferenceCopyButton:
    def test_copy_copies_clean_display_text_and_raw_fallback(self, monkeypatch):
        panel = _panel(SubtitleFormat.ASS, ["Default"])
        copied = []
        fake_clipboard = SimpleNamespace(set=copied.append)
        monkeypatch.setattr(panel, "get_clipboard", lambda: fake_clipboard)

        panel.set_reference_text(r"{\i1}Hello\NWorld{\i0}")
        panel.ref_copy_btn.emit("clicked")
        assert copied == ["Hello\nWorld"]

        # Tag-only ASS cue falls back to raw original text rather than "(Empty)".
        panel.set_reference_text(r"{\i1\b1}")
        panel.ref_copy_btn.emit("clicked")
        assert copied == ["Hello\nWorld", r"{\i1\b1}"]

        # Empty string does not overwrite clipboard with "(Empty)".
        panel.set_reference_text("")
        panel.on_ref_copy(None)
        assert copied == ["Hello\nWorld", r"{\i1\b1}"]

    def test_copy_safe_when_headless_or_clipboard_unavailable(self, monkeypatch):
        panel = _panel(SubtitleFormat.SRT)
        panel.set_reference_text("Original subtitle text")

        # Simulate headless environment with no GDK display.
        monkeypatch.setattr(panel, "get_display", lambda: None)
        monkeypatch.setattr(Gdk.Display, "get_default", staticmethod(lambda: None))
        panel.ref_copy_btn.emit("clicked")

        # Simulate missing clipboard object.
        monkeypatch.setattr(panel, "get_display", lambda: object())
        monkeypatch.setattr(panel, "get_clipboard", lambda: None)
        panel.ref_copy_btn.emit("clicked")

        # Simulate clipboard raising an error.
        def _boom(_text):
            raise RuntimeError("clipboard unavailable")

        monkeypatch.setattr(panel, "get_clipboard", lambda: SimpleNamespace(set=_boom))
        panel.ref_copy_btn.emit("clicked")

    def test_style_css_parses_reference_and_pill_rules_cleanly(self):
        css_path = Path(__file__).resolve().parent.parent / "data" / "style.css"
        css = css_path.read_text(encoding="utf-8")

        provider = Gtk.CssProvider()
        errors = []
        provider.connect("parsing-error", lambda _p, _s, err: errors.append(str(err)))
        provider.load_from_string(css)
        assert errors == []


@pytest.mark.unit
class TestReferenceStyleTokens:
    def test_style_css_defines_reference_and_translation_pill_variants(self):
        css_path = Path(__file__).resolve().parent.parent / "data" / "style.css"
        css = css_path.read_text(encoding="utf-8")

        for selector in (
            ".reference-text-card",
            ".reference-header",
            ".reference-text-body",
            ".translation-pill",
            ".translation-pill.translated",
            ".translation-pill.edited",
            ".translation-pill.failed",
            ".translation-pill.skipped",
        ):
            assert selector in css
