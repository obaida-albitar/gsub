"""GTK widget tests for the timeline's gesture controllers.

Real pointer event sequences are impractical headless, so the drag handlers
are driven directly with fabricated gestures (same start-point/offset math
the real events produce). Requires a display; skipped automatically when
none is available (same gating as test_subtitle_list_view.py).
"""

import pytest

try:
    from gi.repository import Gdk, GObject, Gtk

    from gsub.resources import register_resources

    register_resources()
    try:
        Gtk.init()
    except Exception:
        pass
    from gsub.widgets.timeline import TimelineWidget  # noqa: E402
    CTRL = Gdk.ModifierType.CONTROL_MASK
    _HAS_DISPLAY = Gdk.Display.get_default() is not None
except Exception:  # pragma: no cover - environment without GTK
    _HAS_DISPLAY = False

pytestmark = pytest.mark.skipif(
    not _HAS_DISPLAY, reason="no display available for GTK widget tests"
)

WIDTH = 600  # fixed fake allocation: with duration 600 s, 1 px = 1 s


class _FakeGesture:
    """The GestureDrag API the timeline handlers touch."""

    def __init__(self, widget, start_x=0.0, state=0, button=2):
        self._widget = widget
        self._start_x = start_x
        self._state = state
        self._button = button

    def get_start_point(self):
        return (True, self._start_x, 0.0)

    def get_current_event_state(self):
        return self._state

    def get_widget(self):
        return self._widget

    def get_button(self):
        return self._button


class _Recorder:
    """Records every timeline signal emission."""

    def __init__(self, timeline):
        self.events = []
        for name in (
            "seek-requested",
            "position-picked",
            "scrub-started",
            "scrub-ended",
            "region-adjusted",
            "regions-adjusted",
            "region-selected",
            "region-created",
        ):
            timeline.connect(name, self._handler(name))

    def _handler(self, name):
        def handler(_widget, *args):
            self.events.append((name,) + args)

        return handler

    def names(self):
        return [event[0] for event in self.events]


def _make_timeline():
    window = Gtk.Window()
    timeline = TimelineWidget()
    window.set_child(timeline)
    timeline.model.set_duration(600.0)
    # Unmapped widgets have no allocation: fake a fixed width so the
    # px -> seconds math behaves as on screen.
    timeline.get_width = lambda: WIDTH
    timeline.set_subtitle_regions([(100.0, 200.0, 0), (300.0, 350.0, 1)])
    return timeline


class TestSignalsDeclared:
    def test_region_signals_registered(self):
        assert GObject.signal_lookup("region-adjusted", TimelineWidget) != 0
        assert GObject.signal_lookup("region-selected", TimelineWidget) != 0


class TestScrubRegression:
    """Plain left click/drag keeps seeking (no Ctrl, no region grab)."""

    def test_plain_press_drag_release(self):
        timeline = _make_timeline()
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=300.0)

        timeline._on_drag_begin(gesture, 300.0, 5.0)
        assert recorder.names() == ["scrub-started"]
        timeline._on_drag_update(gesture, 50.0, 0.0)
        assert ("seek-requested", 350.0) in recorder.events
        timeline._on_drag_end(gesture, 50.0, 0.0)

        assert ("position-picked", 350.0) in recorder.events
        assert recorder.names()[-1] == "scrub-ended"
        assert timeline._region_drag is None
        assert timeline._scrubbing is False

    def test_ctrl_press_outside_regions_still_scrubs(self):
        timeline = _make_timeline()
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=250.0, state=CTRL)

        timeline._on_drag_begin(gesture, 250.0, 5.0)
        assert recorder.names() == ["scrub-started"]
        assert timeline._region_drag is None
        assert timeline._scrubbing is True


class TestRegionDrag:
    def _ctrl_gesture(self, timeline, start_x):
        return _FakeGesture(timeline, start_x=start_x, state=CTRL)

    def test_ctrl_press_inside_region_begins_drag_without_scrub(self):
        timeline = _make_timeline()
        recorder = _Recorder(timeline)

        timeline._on_drag_begin(self._ctrl_gesture(timeline, 150.0), 150.0, 5.0)

        assert timeline._region_drag is not None
        assert timeline._region_drag["position"] == 0
        assert timeline._region_drag["mode"] == "move"
        assert recorder.events == []  # no scrub-started, no seeks
        assert timeline._scrubbing is False

    def test_ctrl_press_near_edges_grabs_edge(self):
        timeline = _make_timeline()
        timeline._on_drag_begin(self._ctrl_gesture(timeline, 101.0), 101.0, 5.0)
        assert timeline._region_drag["mode"] == "resize-start"

        timeline2 = _make_timeline()
        timeline2._on_drag_begin(self._ctrl_gesture(timeline2, 199.0), 199.0, 5.0)
        assert timeline2._region_drag["mode"] == "resize-end"

    def test_drag_then_release_emits_region_adjusted(self):
        timeline = _make_timeline()
        recorder = _Recorder(timeline)
        gesture = self._ctrl_gesture(timeline, 150.0)

        timeline._on_drag_begin(gesture, 150.0, 5.0)
        timeline._on_drag_update(gesture, 50.0, 0.0)
        # Preview follows the pointer without touching the stored region.
        assert timeline._region_drag["preview_start"] == pytest.approx(150.0)
        assert timeline.model.subtitle_regions[0][:2] == (100.0, 200.0)
        timeline._on_drag_end(gesture, 50.0, 0.0)

        assert recorder.events == [("region-adjusted", 0, 150000, 250000)]
        assert timeline._region_drag is None

    def test_move_clamped_at_zero(self):
        timeline = _make_timeline()
        recorder = _Recorder(timeline)
        gesture = self._ctrl_gesture(timeline, 110.0)

        timeline._on_drag_begin(gesture, 110.0, 5.0)
        timeline._on_drag_update(gesture, -200.0, 0.0)
        timeline._on_drag_end(gesture, -200.0, 0.0)

        assert recorder.events == [("region-adjusted", 0, 0, 100000)]

    def test_resize_release(self):
        timeline = _make_timeline()
        recorder = _Recorder(timeline)
        gesture = self._ctrl_gesture(timeline, 101.0)

        timeline._on_drag_begin(gesture, 101.0, 5.0)
        timeline._on_drag_update(gesture, -21.0, 0.0)
        timeline._on_drag_end(gesture, -21.0, 0.0)

        assert recorder.events == [("region-adjusted", 0, 80000, 200000)]

    def test_resize_enforces_min_length(self):
        timeline = _make_timeline()
        recorder = _Recorder(timeline)
        gesture = self._ctrl_gesture(timeline, 199.0)

        timeline._on_drag_begin(gesture, 199.0, 5.0)
        # Pointer dragged to 100.01 s: the end stops 50 ms past the start.
        timeline._on_drag_update(gesture, -98.99, 0.0)
        timeline._on_drag_end(gesture, -98.99, 0.0)

        assert recorder.events == [("region-adjusted", 0, 100000, 100050)]

    def test_tiny_ctrl_click_selects(self):
        timeline = _make_timeline()
        recorder = _Recorder(timeline)
        gesture = self._ctrl_gesture(timeline, 150.0)

        timeline._on_drag_begin(gesture, 150.0, 5.0)
        timeline._on_drag_end(gesture, 0.0, 0.0)

        assert recorder.events == [("region-selected", 0)]

    def test_movement_under_threshold_still_selects(self):
        timeline = _make_timeline()
        recorder = _Recorder(timeline)
        gesture = self._ctrl_gesture(timeline, 150.0)

        timeline._on_drag_begin(gesture, 150.0, 5.0)
        timeline._on_drag_update(gesture, 2.0, 2.0)  # ~2.8 px travel
        timeline._on_drag_end(gesture, 2.0, 2.0)

        assert recorder.events == [("region-selected", 0)]


class TestSelectedEdgeResize:
    """Plain (no modifier) drags of the selected region's edge handles."""

    def test_plain_press_on_selected_edge_begins_resize_without_scrub(self):
        timeline = _make_timeline()
        timeline.set_selected_position(0)
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=101.0)

        timeline._on_drag_begin(gesture, 101.0, 5.0)

        assert timeline._region_drag is not None
        assert timeline._region_drag["position"] == 0
        assert timeline._region_drag["mode"] == "resize-start"
        assert recorder.events == []  # no scrub-started, no seeks
        assert timeline._scrubbing is False

    def test_plain_press_on_selected_end_edge_grabs_end(self):
        timeline = _make_timeline()
        timeline.set_selected_position(0)
        timeline._on_drag_begin(_FakeGesture(timeline, start_x=199.0), 199.0, 5.0)
        assert timeline._region_drag["mode"] == "resize-end"

    def test_plain_edge_drag_release_emits_exact_ms(self):
        timeline = _make_timeline()
        timeline.set_selected_position(0)
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=199.0)

        timeline._on_drag_begin(gesture, 199.0, 5.0)
        timeline._on_drag_update(gesture, -49.0, 0.0)  # pointer at 150 s
        timeline._on_drag_end(gesture, -49.0, 0.0)

        assert recorder.events == [("region-adjusted", 0, 100000, 150000)]
        assert timeline._region_drag is None

    def test_plain_press_on_selected_body_still_scrubs(self):
        # Regression: the selected region's body stays scrub/seek territory.
        timeline = _make_timeline()
        timeline.set_selected_position(0)
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=150.0)

        timeline._on_drag_begin(gesture, 150.0, 5.0)
        assert recorder.names() == ["scrub-started"]
        assert timeline._region_drag is None
        assert timeline._scrubbing is True
        timeline._on_drag_update(gesture, 20.0, 0.0)
        assert ("seek-requested", 170.0) in recorder.events
        timeline._on_drag_end(gesture, 20.0, 0.0)
        assert ("position-picked", 170.0) in recorder.events
        assert recorder.names()[-1] == "scrub-ended"

    def test_plain_press_on_unselected_region_edge_still_scrubs(self):
        # Without Ctrl only the selected region reacts; the edge of another
        # region keeps seeking/scrubbing like empty timeline space.
        timeline = _make_timeline()
        timeline.set_selected_position(0)
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=301.0)

        timeline._on_drag_begin(gesture, 301.0, 5.0)

        assert recorder.names() == ["scrub-started"]
        assert timeline._region_drag is None
        assert timeline._scrubbing is True

    def test_ctrl_edge_on_unselected_region_still_resizes(self):
        # Regression: Ctrl keeps working on any region, selected or not.
        timeline = _make_timeline()
        timeline.set_selected_position(0)
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=301.0, state=CTRL)

        timeline._on_drag_begin(gesture, 301.0, 5.0)
        assert timeline._region_drag["position"] == 1
        assert timeline._region_drag["mode"] == "resize-start"
        timeline._on_drag_update(gesture, -10.0, 0.0)  # pointer at 291 s
        timeline._on_drag_end(gesture, -10.0, 0.0)

        assert recorder.events == [("region-adjusted", 1, 291000, 350000)]

    def test_noop_release_emits_nothing(self):
        # A plain grab released without moving: no select, no adjustment.
        timeline = _make_timeline()
        timeline.set_selected_position(0)
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=101.0)

        timeline._on_drag_begin(gesture, 101.0, 5.0)
        timeline._on_drag_end(gesture, 0.0, 0.0)

        assert recorder.events == []

    def test_release_with_unchanged_values_emits_nothing(self):
        # A real drag whose clamped bounds round back to the committed ones
        # (end edge pinned at the media duration) must not emit.
        timeline = _make_timeline()
        timeline.set_subtitle_regions([(100.0, 200.0, 0), (590.0, 600.0, 1)])
        timeline.set_selected_position(1)
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=599.0)

        timeline._on_drag_begin(gesture, 599.0, 5.0)
        timeline._on_drag_update(gesture, 50.0, 0.0)  # pointer clamps to 600 s
        timeline._on_drag_end(gesture, 50.0, 0.0)

        assert recorder.events == []

    def test_hover_cursor_over_selected_edge_without_ctrl(self):
        timeline = _make_timeline()
        timeline.set_selected_position(0)
        timeline._hover_x = 101.0

        timeline._update_hover_cursor(_FakeGesture(timeline, start_x=101.0))

        cursor = timeline.get_cursor()
        assert cursor is not None
        assert cursor.get_name() == "ew-resize"

    def test_hover_cursor_over_selected_body_stays_pointer(self):
        timeline = _make_timeline()
        timeline.set_selected_position(0)
        timeline._hover_x = 150.0

        timeline._update_hover_cursor(_FakeGesture(timeline, start_x=150.0))

        cursor = timeline.get_cursor()
        assert cursor is None or cursor.get_name() == "pointer"


class TestOverlappingRegions:
    """Overlapping regions: the selected region wins, hit-test and z-order.

    Setup: region 0 (100-200 s, selected) is drawn beneath region 1
    (150-250 s) in document order. Everything inside the overlap (150-200 s)
    must still grab the selected region's body/edges without Ctrl.
    """

    def _overlapping_timeline(self):
        timeline = _make_timeline()
        timeline.set_subtitle_regions([(100.0, 200.0, 0), (150.0, 250.0, 1)])
        timeline.set_selected_position(0)
        return timeline

    def test_plain_press_on_selected_edge_under_overlap_begins_resize(self):
        timeline = self._overlapping_timeline()
        recorder = _Recorder(timeline)

        timeline._on_drag_begin(_FakeGesture(timeline, start_x=196.0), 196.0, 5.0)

        assert timeline._region_drag is not None
        assert timeline._region_drag["position"] == 0
        assert timeline._region_drag["mode"] == "resize-end"
        assert recorder.events == []  # no scrub started
        assert timeline._scrubbing is False

    def test_ctrl_press_on_selected_edge_under_overlap_grabs_it_too(self):
        timeline = self._overlapping_timeline()
        gesture = _FakeGesture(timeline, start_x=196.0, state=CTRL)

        timeline._on_drag_begin(gesture, 196.0, 5.0)
        assert timeline._region_drag["position"] == 0
        assert timeline._region_drag["mode"] == "resize-end"

        timeline._on_drag_update(gesture, -46.0, 0.0)  # pointer at 150 s
        timeline._on_drag_end(gesture, -46.0, 0.0)
        assert timeline._region_drag is None

    def test_selected_region_resize_commits_from_under_overlap(self):
        timeline = self._overlapping_timeline()
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=196.0)

        timeline._on_drag_begin(gesture, 196.0, 5.0)
        timeline._on_drag_update(gesture, -46.0, 0.0)
        timeline._on_drag_end(gesture, -46.0, 0.0)

        assert recorder.events == [("region-adjusted", 0, 100000, 150000)]

    def test_ctrl_click_inside_overlap_stays_on_selected_region(self):
        # Tradeoff: within the overlap the selected region wins hit-testing,
        # so Ctrl+click re-selects it; the overlapping entry is reachable via
        # the part of its region outside the overlap (next test).
        timeline = self._overlapping_timeline()
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=175.0, state=CTRL)

        timeline._on_drag_begin(gesture, 175.0, 5.0)
        timeline._on_drag_end(gesture, 0.0, 0.0)

        assert recorder.events == [("region-selected", 0)]

    def test_ctrl_click_on_unoverlapped_part_selects_other_region(self):
        timeline = self._overlapping_timeline()
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=220.0, state=CTRL)

        timeline._on_drag_begin(gesture, 220.0, 5.0)
        timeline._on_drag_end(gesture, 0.0, 0.0)

        assert recorder.events == [("region-selected", 1)]

    def test_hover_cursor_over_selected_edge_under_overlap(self):
        timeline = self._overlapping_timeline()
        timeline._hover_x = 196.0

        timeline._update_hover_cursor(_FakeGesture(timeline, start_x=196.0))

        cursor = timeline.get_cursor()
        assert cursor is not None
        assert cursor.get_name() == "ew-resize"

    def test_selected_region_painted_last_with_handles_on_top(self):
        # Z-order: capture the paint calls and assert the selected region is
        # painted after the unselected ones, its edge handles after that.
        timeline = self._overlapping_timeline()
        order = []
        timeline._paint_regions = lambda cr, regions, *args: order.append(
            ("paint", [r[2] for r in regions])
        )
        timeline._draw_edge_handles = lambda cr, content_h, x_at, regions: order.append(
            ("handles", [r[2] for r in regions])
        )

        timeline._draw_regions(object(), 36.0, lambda t: t)

        assert order == [("paint", [1]), ("paint", [0]), ("handles", [0])]


class TestPanDrag:
    """Middle/right-button drag pans the view 1:1 with the pointer."""

    def test_drag_pans_view(self):
        timeline = _make_timeline()
        timeline.model.set_zoom_window(100.0, 160.0)  # 60 s window, 10 px/s
        gesture = _FakeGesture(timeline, start_x=300.0)

        timeline._on_pan_begin(gesture, 300.0, 5.0)
        assert timeline._panning is True
        timeline._on_pan_update(gesture, 20.0, 0.0)

        assert timeline.model.view_start == pytest.approx(98.0)  # 20 px = 2 s
        assert timeline.model.window() == pytest.approx(60.0)
        timeline._on_pan_end(gesture, 20.0, 0.0)
        assert timeline._panning is False

    def test_pan_clamps_at_start_of_media(self):
        timeline = _make_timeline()
        timeline.model.set_zoom_window(10.0, 70.0)  # 10 px/s
        gesture = _FakeGesture(timeline, start_x=300.0)

        timeline._on_pan_begin(gesture, 300.0, 5.0)
        timeline._on_pan_update(gesture, 200.0, 0.0)  # -20 s, past 0

        assert timeline.model.view_start == 0.0
        assert timeline.model.window() == pytest.approx(60.0)

    def test_click_without_movement_is_noop(self):
        timeline = _make_timeline()
        timeline.model.set_zoom_window(100.0, 160.0)
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=300.0)

        timeline._on_pan_begin(gesture, 300.0, 5.0)
        timeline._on_pan_end(gesture, 0.0, 0.0)

        assert timeline.model.view_start == pytest.approx(100.0)
        assert recorder.events == []

    def test_shift_scroll_pan_unaffected(self):
        timeline = _make_timeline()
        timeline.model.set_zoom_window(100.0, 160.0)
        before = timeline.model.view_start
        timeline.model.pan(10.0)
        assert timeline.model.view_start == pytest.approx(before + 10.0)


class TestSelectedRegion:
    def test_set_selected_position(self):
        timeline = _make_timeline()
        timeline.set_selected_position(1)
        assert timeline._selected_position == 1
        timeline.set_selected_position(-1)
        assert timeline._selected_position == -1

    def test_edge_handles_follow_selection(self):
        timeline = _make_timeline()
        assert timeline.has_edge_handles() is False  # nothing selected
        timeline.set_selected_position(0)
        assert timeline.has_edge_handles() is True
        timeline.set_selected_position(-1)
        assert timeline.has_edge_handles() is False

    def test_edge_handles_need_a_matching_region(self):
        timeline = _make_timeline()
        timeline.set_selected_position(7)  # no such region
        assert timeline.has_edge_handles() is False

    def test_edge_handles_hidden_when_region_scrolled_out(self):
        timeline = _make_timeline()
        timeline.set_selected_position(0)
        assert timeline.has_edge_handles() is True
        timeline.model.set_zoom_window(300.0, 350.0)  # region 0 out of view
        assert timeline.has_edge_handles() is False


class TestDenseRegionPainting:
    """Span merging and z-order when painting heavy subtitle files (> 128 cues)."""

    def test_merge_pixel_spans_collapses_overlapping_and_adjacent(self):
        # 200 overlapping regions in [10, 20] and an isolated region at [100, 110].
        regions = [(10.0 + (i % 10) * 0.5, 15.0 + (i % 10) * 0.5, i) for i in range(200)]
        regions.append((100.0, 110.0, 200))
        affine_spans = TimelineWidget._merge_pixel_spans(regions, lambda t: t * 2.0)
        assert affine_spans == [(20.0, 39.0), (200.0, 220.0)]

        # Non-affine callable takes the general fallback with identical output.
        non_affine_spans = TimelineWidget._merge_pixel_spans(
            regions, lambda t: t * 2.0 + (0.0 if t < 500.0 else 1.0)
        )
        assert non_affine_spans == [(20.0, 39.0), (200.0, 220.0)]

    def test_paint_regions_handles_thousands_of_overlapping_regions(self):
        import cairo

        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 600, 36)
        cr = cairo.Context(surf)
        # 5,000 overlapping regions across 600 s.
        regions = [(i * 0.05, i * 0.05 + 0.2, i) for i in range(5000)]
        TimelineWidget._paint_regions(
            cr,
            regions,
            (0.35, 0.55, 0.85, 0.30),
            (0.35, 0.55, 0.85, 0.55),
            1.0,
            20.0,
            lambda t: t,
            5.0,
        )
        # Smoke check: Cairo painted non-empty pixels onto the surface.
        surf.flush()
        assert any(surf.get_data())

    def test_narrow_spans_use_rectangle_instead_of_arcs(self):
        class _CountingCr:
            def __init__(self):
                self.rects = 0
                self.arcs = 0

            def set_source_rgba(self, *_args):
                pass

            def set_line_width(self, _w):
                pass

            def rectangle(self, *_args):
                self.rects += 1

            def new_sub_path(self):
                pass

            def arc(self, *_args):
                self.arcs += 1

            def close_path(self):
                pass

            def fill(self):
                pass

            def stroke(self):
                pass

        cr = _CountingCr()
        # Narrow region (width = 2.0 px < 4.0) uses cr.rectangle, no arcs.
        TimelineWidget._paint_regions(
            cr,
            [(10.0, 12.0, 0)],
            (0.35, 0.55, 0.85, 0.30),
            (0.35, 0.55, 0.85, 0.55),
            1.0,
            20.0,
            lambda t: t,
            5.0,
        )
        assert cr.rects == 2  # fill + stroke
        assert cr.arcs == 0

        # Wide region (width = 20.0 px >= 4.0) keeps rounded corners (4 arcs x 2).
        cr2 = _CountingCr()
        TimelineWidget._paint_regions(
            cr2,
            [(10.0, 30.0, 0)],
            (0.35, 0.55, 0.85, 0.30),
            (0.35, 0.55, 0.85, 0.55),
            1.0,
            20.0,
            lambda t: t,
            5.0,
        )
        assert cr2.rects == 0
        assert cr2.arcs == 8

    def test_dense_draw_regions_preserves_z_order_and_drag_exclusion(self):
        timeline = _make_timeline()
        # 200 regions (exceeds merge threshold): 0..198 in [10, 50], 199 isolated at [400, 420].
        regions = [(10.0 + (i % 10), 40.0 + (i % 10), i) for i in range(199)]
        regions.append((400.0, 420.0, 199))
        timeline.set_subtitle_regions(regions)
        timeline.set_selected_position(199)

        painted = []
        timeline._paint_regions = lambda cr, regs, *args: painted.append(
            ("paint", list(regs))
        )
        timeline._draw_edge_handles = lambda cr, content_h, x_at, regs: painted.append(
            ("handles", list(regs))
        )

        timeline._draw_regions(object(), 20.0, lambda t: t)

        assert len(painted) == 3
        # Normal layer excludes selected isolated region 199 and merges 0..198.
        assert painted[0] == ("paint", [(10.0, 49.0, -1)])
        assert painted[1] == ("paint", [(400.0, 420.0, 199)])
        assert painted[2] == ("handles", [(400.0, 420.0, 199)])

        # While dragging the selected region, no ghost remains at [400, 420].
        painted.clear()
        timeline._region_drag = {
            "position": 199,
            "mode": "move",
            "orig_start": 400.0,
            "orig_end": 420.0,
            "anchor_time": 410.0,
            "moved": True,
            "preview_start": 450.0,
            "preview_end": 470.0,
            "select_on_click": True,
        }
        timeline._draw_regions(object(), 20.0, lambda t: t)
        assert painted[0] == ("paint", [(10.0, 49.0, -1)])
        assert painted[1] == ("paint", [(450.0, 470.0, 199)])
        assert painted[2] == ("handles", [(450.0, 470.0, 199)])


class TestV9TimelineFeatures:
    def test_multi_select_ctrl_drag_emits_regions_adjusted(self):
        timeline = _make_timeline()
        timeline.set_selected_positions([0, 1])
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=150.0, state=CTRL)

        timeline._on_drag_begin(gesture, 150.0, 5.0)
        assert timeline._region_drag is not None
        assert timeline._region_drag["multi_origins"] == {
            0: (100.0, 200.0),
            1: (300.0, 350.0),
        }
        timeline._on_drag_update(gesture, 10.0, 0.0)
        timeline._on_drag_end(gesture, 10.0, 0.0)

        assert recorder.events == [
            ("regions-adjusted", [(0, 110000, 210000), (1, 310000, 360000)])
        ]

    def test_shift_drag_creates_new_region(self):
        timeline = _make_timeline()
        timeline.set_time_step_ms(10)
        recorder = _Recorder(timeline)
        shift = Gdk.ModifierType.SHIFT_MASK
        gesture = _FakeGesture(timeline, start_x=220.0, state=shift)

        timeline._on_drag_begin(gesture, 220.0, 5.0)
        timeline._on_drag_update(gesture, 30.0, 0.0)
        timeline._on_drag_end(gesture, 30.0, 0.0)

        assert recorder.events == [("region-created", 220000, 250000)]

    def test_scaled_smooth_scroll(self):
        timeline = _make_timeline()
        timeline.model.set_position(100.0)
        recorder = _Recorder(timeline)
        ctrl = _FakeGesture(timeline, state=0)
        timeline._on_scroll(ctrl, 0.0, -0.25)
        assert recorder.events == [("seek-requested", 100.25)]

    def test_waveform_progress_and_error_setters(self):
        timeline = _make_timeline()
        timeline.set_waveform_progress(0.5)
        assert timeline._waveform_progress == 0.5
        timeline.set_waveform_error("Waveform unavailable")
        assert timeline._waveform_error == "Waveform unavailable"


class TestZoomedPlaybackAutoFollow:
    """DAW/NLE-style auto-follow: manual scroll/pan away stays put during playback."""

    def test_normal_zoomed_playback_auto_follows_smoothly(self):
        timeline = _make_timeline()
        timeline.model.set_zoom_window(100.0, 160.0)
        timeline.set_position(120.0)
        assert timeline.model.view_start == pytest.approx(100.0)
        assert timeline.auto_follow_paused is False

        # Playhead crosses right edge -> viewport advances.
        timeline.set_position(165.0)
        assert timeline.model.view_start == pytest.approx(159.0)
        assert timeline.model.view_end == pytest.approx(219.0)

    def test_pan_drag_ahead_and_behind_suspends_auto_follow_during_playback(self):
        timeline = _make_timeline()
        timeline.model.set_zoom_window(100.0, 160.0)  # 10 px/s
        timeline.set_position(120.0)

        # Pan ahead so view moves to [170, 230] (playhead 120 is behind view).
        gesture = _FakeGesture(timeline, start_x=300.0, button=2)
        timeline._on_pan_begin(gesture, 300.0, 5.0)
        timeline._on_pan_update(gesture, -700.0, 0.0)  # +70 s -> [170, 230]
        timeline._on_pan_end(gesture, -700.0, 0.0)
        assert timeline.model.view_start == pytest.approx(170.0)
        assert timeline.auto_follow_paused is True

        # Playback ticks while playhead is behind view must NOT snap back.
        for pos in (121.0, 130.0, 150.0, 169.5):
            timeline.set_position(pos)
            assert timeline.model.view_start == pytest.approx(170.0)
            assert timeline.auto_follow_paused is True

        # Playhead naturally enters the visible window -> auto-follow resumes cleanly!
        timeline.set_position(175.0)
        assert timeline.model.view_start == pytest.approx(170.0)
        assert timeline.auto_follow_paused is False

        # Once playhead crosses the right edge, auto-follow pages forward again.
        timeline.set_position(235.0)
        assert timeline.model.view_start == pytest.approx(229.0)

        # Now pan BEHIND the playhead (inspect earlier cues while playing forward).
        gesture2 = _FakeGesture(timeline, start_x=300.0, button=3)
        timeline._on_pan_begin(gesture2, 300.0, 5.0)
        timeline._on_pan_update(gesture2, 1000.0, 0.0)  # -100 s -> [129, 189]
        timeline._on_pan_end(gesture2, 1000.0, 0.0)
        assert timeline.model.view_start == pytest.approx(129.0)
        assert timeline.auto_follow_paused is True

        for pos in (236.0, 240.0, 260.0):
            timeline.set_position(pos)
            assert timeline.model.view_start == pytest.approx(129.0)
            assert timeline.auto_follow_paused is True

    def test_scrollbar_scroll_view_to_suspends_and_resumes_auto_follow(self):
        timeline = _make_timeline()
        timeline.model.set_zoom_window(100.0, 160.0)
        timeline.set_position(120.0)

        # Scroll ahead via scrollbar.
        timeline.scroll_view_to(300.0)
        assert timeline.model.view_start == pytest.approx(300.0)
        assert timeline.auto_follow_paused is True

        timeline.set_position(125.0)
        assert timeline.model.view_start == pytest.approx(300.0)

        # Scroll back so playhead is visible again -> resumes auto-follow.
        timeline.scroll_view_to(100.0)
        assert timeline.auto_follow_paused is False
        timeline.set_position(165.0)
        assert timeline.model.view_start == pytest.approx(159.0)

    def test_shift_scroll_and_horizontal_wheel_suspend_auto_follow(self):
        timeline = _make_timeline()
        timeline.model.set_zoom_window(100.0, 160.0)
        timeline.set_position(105.0)

        # Shift+scroll right moves view ahead past playhead.
        shift_ctrl = _FakeGesture(timeline, state=Gdk.ModifierType.SHIFT_MASK)
        timeline._on_scroll(shift_ctrl, 0.0, -2.0)  # +12 s -> [112, 172]
        assert timeline.model.view_start == pytest.approx(112.0)
        assert timeline.auto_follow_paused is True
        timeline.set_position(106.0)
        assert timeline.model.view_start == pytest.approx(112.0)

        # Horizontal touchpad swipe (with slight vertical wobble dy=0.1) pans and stays put.
        plain_ctrl = _FakeGesture(timeline, state=0)
        timeline._on_scroll(plain_ctrl, -2.0, 0.1)  # +12 s -> [124, 184]
        assert timeline.model.view_start == pytest.approx(124.0)
        assert timeline.auto_follow_paused is True
        timeline.set_position(107.0)
        assert timeline.model.view_start == pytest.approx(124.0)

    def test_explicit_seek_resume_and_reset_zoom_reengage_auto_follow(self):
        timeline = _make_timeline()
        timeline.model.set_zoom_window(100.0, 160.0)
        timeline.set_position(120.0)
        timeline.scroll_view_to(300.0)
        assert timeline.auto_follow_paused is True

        # Explicit seek resumes auto-follow and scrolls to target.
        timeline.resume_auto_follow()
        timeline.set_position(400.0)
        assert timeline.auto_follow_paused is False
        assert timeline.model.view_start == pytest.approx(394.0)

        # Scroll away again, then reset_zoom clears paused state.
        timeline.scroll_view_to(50.0)
        assert timeline.auto_follow_paused is True
        timeline.reset_zoom()
        assert timeline.auto_follow_paused is False
        assert timeline.model.view_start == pytest.approx(0.0)
        assert timeline.model.view_end == pytest.approx(600.0)

    def test_auto_follow_preference_disabled_never_scrolls(self):
        timeline = _make_timeline()
        timeline.set_auto_follow(False)
        timeline.model.set_zoom_window(100.0, 160.0)
        timeline.set_position(300.0)
        assert timeline.model.view_start == pytest.approx(100.0)


class TestRightClickRegionSelection:
    """Right-clicking a subtitle region selects it; right-dragging still pans."""

    def test_right_click_on_region_selects_and_emits_signal(self):
        timeline = _make_timeline()
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=150.0, button=3)

        timeline._on_pan_begin(gesture, 150.0, 5.0)
        timeline._on_pan_end(gesture, 0.0, 0.0)

        assert timeline._selected_position == 0
        assert timeline._selected_positions == [0]
        assert recorder.events == [("region-selected", 0)]

    def test_right_click_with_tiny_jitter_still_selects_without_panning(self):
        timeline = _make_timeline()
        timeline.model.set_zoom_window(100.0, 160.0)
        recorder = _Recorder(timeline)
        # x=300 in [100, 160] -> t=130 s -> region 0.
        gesture = _FakeGesture(timeline, start_x=300.0, button=3)

        timeline._on_pan_begin(gesture, 300.0, 5.0)
        timeline._on_pan_update(gesture, 1.5, 1.0)  # ~1.8 px < threshold
        timeline._on_pan_end(gesture, 1.5, 1.0)

        assert timeline.model.view_start == pytest.approx(100.0)
        assert timeline._selected_position == 0
        assert recorder.events == [("region-selected", 0)]

    def test_right_click_on_empty_space_is_noop(self):
        timeline = _make_timeline()
        timeline.set_selected_position(1)
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=250.0, button=3)

        timeline._on_pan_begin(gesture, 250.0, 5.0)
        timeline._on_pan_end(gesture, 0.0, 0.0)

        assert timeline._selected_position == 1
        assert recorder.events == []

    def test_right_drag_starting_on_region_pans_without_selecting(self):
        timeline = _make_timeline()
        timeline.model.set_zoom_window(100.0, 160.0)  # 10 px/s
        recorder = _Recorder(timeline)
        gesture = _FakeGesture(timeline, start_x=300.0, button=3)

        timeline._on_pan_begin(gesture, 300.0, 5.0)
        timeline._on_pan_update(gesture, 20.0, 0.0)
        timeline._on_pan_end(gesture, 20.0, 0.0)

        assert timeline.model.view_start == pytest.approx(98.0)
        assert timeline._selected_position == -1
        assert recorder.events == []

    def test_right_click_respects_overlap_selection_priority(self):
        timeline = _make_timeline()
        timeline.set_subtitle_regions([(100.0, 200.0, 0), (150.0, 250.0, 1)])
        timeline.set_selected_position(0)
        recorder = _Recorder(timeline)

        # Inside overlap -> keeps primary selected region 0.
        g_overlap = _FakeGesture(timeline, start_x=175.0, button=3)
        timeline._on_pan_begin(g_overlap, 175.0, 5.0)
        timeline._on_pan_end(g_overlap, 0.0, 0.0)
        assert recorder.events == [("region-selected", 0)]

        # Outside overlap -> selects region 1.
        recorder.events.clear()
        g_other = _FakeGesture(timeline, start_x=220.0, button=3)
        timeline._on_pan_begin(g_other, 220.0, 5.0)
        timeline._on_pan_end(g_other, 0.0, 0.0)
        assert timeline._selected_position == 1
        assert recorder.events == [("region-selected", 1)]

    def test_right_click_select_while_scrolled_ahead_does_not_snap_back(self):
        timeline = _make_timeline()
        timeline.model.set_zoom_window(0.0, 60.0)
        timeline.set_position(10.0)
        timeline.scroll_view_to(290.0)  # view [290, 350] covering region 1 [300, 350]
        assert timeline.auto_follow_paused is True
        recorder = _Recorder(timeline)

        gesture = _FakeGesture(timeline, start_x=300.0, button=3)  # t = 320 s
        timeline._on_pan_begin(gesture, 300.0, 5.0)
        timeline._on_pan_end(gesture, 0.0, 0.0)

        assert timeline._selected_position == 1
        assert recorder.events == [("region-selected", 1)]
        assert timeline.auto_follow_paused is True
        timeline.set_position(12.0)
        assert timeline.model.view_start == pytest.approx(290.0)


class TestTimelineReviewFixes:
    """Create-drag guards, gesture cancel, sparse multi-select drag, and lazy labels."""

    def test_create_drag_guards_auto_follow_cursor_pan_scroll_and_hover(self):
        timeline = _make_timeline()
        timeline.model.set_zoom_window(100.0, 160.0)
        shift = Gdk.ModifierType.SHIFT_MASK
        gesture = _FakeGesture(timeline, start_x=100.0, state=shift)
        timeline._on_drag_begin(gesture, 100.0, 5.0)
        assert timeline._create_drag is not None

        # 1. set_position must not auto-follow while Shift+Drag is active.
        timeline.set_position(400.0)
        assert timeline.model.view_start == pytest.approx(100.0)

        # 2. _update_hover_cursor must preserve crosshair cursor.
        timeline._hover_x = 150.0
        timeline._update_hover_cursor(_FakeGesture(timeline, start_x=150.0))
        assert timeline.get_cursor().get_name() == "crosshair"

        # 3. _on_pan_begin must be blocked.
        timeline._on_pan_begin(_FakeGesture(timeline, start_x=200.0, button=2), 200.0, 5.0)
        assert timeline._panning is False

        # 4. _on_scroll must be suppressed.
        assert timeline._on_scroll(_FakeGesture(timeline, state=CTRL), 0.0, -1.0) is True
        assert timeline.model.window() == pytest.approx(60.0)

        # 5. _draw must suppress hover indicator during _create_drag.
        hover_drawn = []
        timeline._draw_hover = lambda *a: hover_drawn.append(a)
        import cairo

        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 600, 36)
        timeline._draw(timeline, cairo.Context(surf), 600, 36)
        assert hover_drawn == []

    def test_gesture_cancel_clears_scrub_region_create_and_pan_state(self):
        timeline = _make_timeline()
        recorder = _Recorder(timeline)

        # Cancel scrub -> clears _scrubbing and emits scrub-ended (no position-picked).
        g_scrub = _FakeGesture(timeline, start_x=250.0)
        timeline._on_drag_begin(g_scrub, 250.0, 5.0)
        assert timeline._scrubbing is True
        timeline._on_drag_cancel(g_scrub, None)
        assert timeline._scrubbing is False
        assert recorder.names() == ["scrub-started", "scrub-ended"]

        # Cancel region drag -> clears without emitting region-adjusted/selected.
        recorder.events.clear()
        g_reg = _FakeGesture(timeline, start_x=150.0, state=CTRL)
        timeline._on_drag_begin(g_reg, 150.0, 5.0)
        assert timeline._region_drag is not None
        timeline._on_drag_cancel(g_reg, None)
        assert timeline._region_drag is None
        assert recorder.events == []

        # Cancel create drag -> clears without emitting region-created.
        g_create = _FakeGesture(timeline, start_x=250.0, state=Gdk.ModifierType.SHIFT_MASK)
        timeline._on_drag_begin(g_create, 250.0, 5.0)
        assert timeline._create_drag is not None
        timeline._on_drag_cancel(g_create, None)
        assert timeline._create_drag is None
        assert recorder.events == []

        # Cancel right-button pan/click -> clears without selecting.
        g_pan = _FakeGesture(timeline, start_x=150.0, button=3)
        timeline._on_pan_begin(g_pan, 150.0, 5.0)
        assert timeline._panning is True
        timeline._on_pan_cancel(g_pan, None)
        assert timeline._panning is False
        assert recorder.events == []

    def test_sparse_multi_select_ctrl_drag_paints_offscreen_cue_dragged_into_view(self):
        timeline = _make_timeline()
        # View is [80, 180]: cue 0 [100, 120] is visible; cue 1 [200, 220] starts off-screen.
        timeline.set_subtitle_regions([(100.0, 120.0, 0), (200.0, 220.0, 1)])
        timeline.model.set_zoom_window(80.0, 180.0)
        timeline.set_selected_positions([0, 1])

        # Drag left by -40 s -> cue 0 moves to [60, 80], cue 1 enters view at [160, 180]!
        timeline._region_drag = {
            "position": 0,
            "mode": "move",
            "orig_start": 100.0,
            "orig_end": 120.0,
            "anchor_time": 110.0,
            "moved": True,
            "preview_start": 60.0,
            "preview_end": 80.0,
            "select_on_click": True,
            "multi_origins": {0: (100.0, 120.0), 1: (200.0, 220.0)},
        }
        painted = []
        timeline._paint_regions = lambda cr, regs, *args: painted.append(list(regs))
        timeline._draw_edge_handles = lambda *args: None
        timeline._draw_regions(object(), 20.0, lambda t: t)

        # Selected layer must include off-screen cue 1 now dragged into [160, 180].
        selected_painted = painted[1]
        assert (160.0, 180.0, 1) in selected_painted

    def test_lazy_entry_label_provider_caches_and_resolves_only_visible_cues(self):
        timeline = _make_timeline()
        calls = []
        timeline.set_entry_label_provider(lambda pos: (calls.append(pos), f"Cue {pos}")[1])
        assert calls == []
        assert timeline._get_entry_label(0) == "Cue 0"
        assert timeline._get_entry_label(0) == "Cue 0"  # cached
        assert calls == [0]
