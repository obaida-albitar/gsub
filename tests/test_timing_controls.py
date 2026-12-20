"""Timing actions preserve cue content and participate in real undo history."""

from types import SimpleNamespace

import pytest

from gsub.commands import CommandManager
from gsub.models import SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode
from gsub.timing import PlaybackSettings, cue_playback_bounds, timing_at_playhead
from gsub.timing_actions import TimingActionsMixin


def cue(start=1000, end=3000):
    return SubtitleEntry(1, TimeCode.from_milliseconds(start),
                         TimeCode.from_milliseconds(end), "{\\i1}Keep this", actor="Ana", layer=2)


@pytest.mark.parametrize("fmt,seconds,expected", [
    (SubtitleFormat.SRT, 1.2399, 1240),
    (SubtitleFormat.ASS, 1.2399, 1230),
    (SubtitleFormat.SSA, 1.2399, 1230),
    (SubtitleFormat.ASS, 1.29, 1290),
    (SubtitleFormat.SRT, -1, 0),
])
def test_start_from_playhead_preserves_end(fmt, seconds, expected):
    assert timing_at_playhead(cue(), seconds, "start", fmt) == (expected, 3000)


@pytest.mark.parametrize("fmt", list(SubtitleFormat))
def test_end_from_playhead_clamps_to_video_without_moving_start(fmt):
    assert timing_at_playhead(cue(), 20, "end", fmt, 4.0) == (1000, 4000)


@pytest.mark.parametrize("endpoint,seconds", [("start", 3), ("start", 4),
                                                ("end", 1), ("end", 0.5)])
def test_invalid_endpoint_change_is_rejected(endpoint, seconds):
    with pytest.raises(ValueError, match="Start time"):
        timing_at_playhead(cue(), seconds, endpoint, SubtitleFormat.SRT)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), None, "bad", True])
def test_invalid_playhead_cannot_mutate_document(bad):
    with pytest.raises(ValueError):
        timing_at_playhead(cue(), bad, "start", SubtitleFormat.SRT)


@pytest.mark.parametrize("arguments,expected", [
    ((100, 2000, 500, 500, 10), (0.0, 2.5)),
    ((1000, 9900, 500, 500, 10), (0.5, 10.0)),
    ((1000, 1010, 0, 0, 10), (1.0, 1.01)),
    ((1000, 3000, 0, 0, None), (1.0, 3.0)),
    ((1000, 3000, 500, 500, 0), (0.5, 3.5)),
])
def test_playback_bounds_use_context_and_clip_to_media(arguments, expected):
    assert cue_playback_bounds(*arguments) == expected


@pytest.mark.parametrize("arguments", [
    (1000, 1000), (-1, 2000), (3000, 2000),
    (1000, 2000, -1, 0), (1000, 2000, 0, 10_001),
    (1000, 2000, 0, 0, 0.9), (float("nan"), 2000),
])
def test_unplayable_cues_and_invalid_context_are_rejected(arguments):
    with pytest.raises(ValueError):
        cue_playback_bounds(*arguments)


@pytest.mark.parametrize("values", [{"speed": 0.1}, {"speed": float("nan")},
    {"speed": True}, {"pre_roll_ms": -1}, {"post_roll_ms": 10001},
    {"pre_roll_ms": 1.5}, {"post_roll_ms": True}])
def test_settings_reject_invalid_values(values):
    with pytest.raises(ValueError):
        PlaybackSettings(**values)


def test_preferences_round_trip_and_corrupt_fields_fall_back_independently():
    settings = PlaybackSettings(speed=0.75, pre_roll_ms=0, post_roll_ms=1000)
    assert PlaybackSettings.from_preferences(settings.to_preferences()) == settings
    assert PlaybackSettings.from_preferences({"playback_speed": "nan",
        "cue_pre_roll_ms": "bad", "cue_post_roll_ms": "1500"}) == PlaybackSettings(post_roll_ms=1500)


class WindowHarness(TimingActionsMixin):
    def __init__(self, fmt=SubtitleFormat.SRT):
        self.document = SubtitleDocument(fmt, entries=[cue()])
        self.current_video_file = "video.mkv"
        self.command_manager = CommandManager()
        self.messages = []
        self.positions = [0]
        self.subtitle_list = SimpleNamespace(
            get_selected_positions=lambda: self.positions,
            refresh_entry=lambda _p: None)
        self.editor_panel = SimpleNamespace(flush_pending_changes=lambda: None,
                                            set_entry=lambda _e, _p: None)
        self.video_player = SimpleNamespace(get_position=lambda: 1.2399, _duration=10,
            queue_subtitle_redraw=lambda: None, refresh_timeline_regions=lambda: None)

    def _show_toast(self, message):
        self.messages.append(message)

    def _update_title(self):
        pass

    def _document_mutated(self):
        pass


@pytest.mark.parametrize("fmt", list(SubtitleFormat))
def test_set_start_is_one_undo_step_and_preserves_content_and_ass_fields(fmt):
    window = WindowHarness(fmt)
    window._on_set_start_here()
    entry = window.document.entries[0]
    assert entry.start_time.total_milliseconds == (
        1240 if fmt in (SubtitleFormat.SRT, SubtitleFormat.VTT) else 1230
    )
    assert entry.end_time.total_milliseconds == 3000
    assert (entry.text, entry.actor, entry.layer) == ("{\\i1}Keep this", "Ana", 2)
    assert window.command_manager.undo()
    assert entry.start_time.total_milliseconds == 1000
    assert not window.command_manager.can_undo()
    assert window.command_manager.redo()
    assert entry.start_time.total_milliseconds != 1000


def test_invalid_end_and_noop_do_not_add_undo_steps():
    window = WindowHarness()
    window.video_player.get_position = lambda: 0.5
    window._on_set_end_here()
    assert not window.command_manager.can_undo()
    assert "Start time" in window.messages[-1]
    window.video_player.get_position = lambda: 1.0
    window._on_set_start_here()
    assert not window.command_manager.can_undo()


@pytest.mark.parametrize("positions,video", [([], "v.mkv"), ([0, 1], "v.mkv"),
                                             ([2], "v.mkv"), ([0], None)])
def test_actions_require_one_valid_selection_and_a_video(positions, video):
    window = WindowHarness()
    window.positions, window.current_video_file = positions, video
    window._on_set_start_here()
    assert not window.command_manager.can_undo()
    assert window.messages


@pytest.mark.parametrize("attribute,value", [("_mpv", None), ("_pending_load_path", "video.mkv")])
def test_timing_action_waits_for_player_to_be_ready(attribute, value):
    window = WindowHarness()
    setattr(window.video_player, attribute, value)
    window._on_set_start_here()
    assert not window.command_manager.can_undo()
    assert "loading" in window.messages[-1]


def test_timing_at_playhead_preserve_duration_shifts_end_when_needed():
    entry = cue(start=1000, end=3000)
    assert timing_at_playhead(entry, 5.0, "start", SubtitleFormat.ASS, preserve_duration=True) == (5000, 7000)
    # Default preserve_duration=False still rejects start >= end
    with pytest.raises(ValueError, match="Start time"):
        timing_at_playhead(entry, 5.0, "start", SubtitleFormat.ASS)


def test_timing_operations_scale_overlap_gap_and_snap():
    from gsub.timing_operations import (
        enforce_min_gap,
        fps_scale_factor,
        resolve_overlaps,
        scale_times,
        snap_to_next,
    )

    factor = fps_scale_factor(24.0, 25.0)
    assert abs(factor - 0.96) < 1e-6

    entries = [
        cue(start=1000, end=3000),
        cue(start=2500, end=4500),
        cue(start=4520, end=6000),
    ]
    scaled = scale_times(entries, 2.0, pivot_ms=1000, step_ms=10)
    assert scaled[0] == (1000, 5000)

    resolved = resolve_overlaps(entries, min_gap_ms=80, step_ms=10, is_ass=True)
    assert resolved[0][1] <= resolved[1][0] - 80

    gapped = enforce_min_gap([cue(1000, 2000), cue(2030, 3000)], min_gap_ms=80, step_ms=10, is_ass=True)
    assert gapped[1][0] - gapped[0][1] >= 80

    snapped = snap_to_next([cue(1000, 2000), cue(2500, 3500)], positions=[0], step_ms=10)
    assert snapped[0] == (1000, 2500)


def test_timing_operations_ass_floor_and_ceil_prevent_overlaps():
    from gsub.timing_operations import enforce_min_gap, resolve_overlaps, snap_to_next

    # Unquantized next start 2006 must floor prev end to 2000 (not round up to 2010)
    resolved = resolve_overlaps([cue(1000, 3000), cue(2006, 4000)], min_gap_ms=0, step_ms=10)
    assert resolved == [(1000, 2000), (2006, 4000)]
    assert resolved[0][1] <= resolved[1][0]

    snapped = snap_to_next([cue(1000, 1500), cue(2006, 4000)], step_ms=10)
    assert snapped == [(1000, 2000), (2006, 4000)]
    assert snapped[0][1] <= snapped[1][0]

    # Do not shrink prev_e backwards if it is already > floor(cur_s)
    snapped_close = snap_to_next([cue(1000, 2002), cue(2006, 4000)], step_ms=10)
    assert snapped_close == [(1000, 2002), (2006, 4000)]

    # Pushed start times must be ceil-quantized to step_ms
    pushed_ov = resolve_overlaps([cue(1000, 1026), cue(1005, 1050)], min_gap_ms=0, step_ms=10)
    assert pushed_ov[1][0] == 1030
    assert pushed_ov[1][0] % 10 == 0
    assert pushed_ov[0][1] <= pushed_ov[1][0]

    gapped_ass = enforce_min_gap([cue(1000, 1006), cue(1026, 2000)], min_gap_ms=80, step_ms=10)
    assert gapped_ass[1][0] == 1090
    assert gapped_ass[1][0] % 10 == 0
    assert gapped_ass[1][0] - gapped_ass[0][1] >= 80


def test_enforce_min_gap_cascades_pushed_cues_without_overlap_or_inversion():
    from gsub.timing_operations import enforce_min_gap

    # Exact repro from review: pushing cue 1 must cascade to cue 2
    result = enforce_min_gap(
        [cue(1000, 1001), cue(1020, 1050), cue(1070, 2000)],
        min_gap_ms=80,
        step_ms=1,
    )
    assert result == [(1000, 1001), (1081, 1082), (1162, 2000)]
    for (s1, e1), (s2, e2) in zip(result, result[1:]):
        assert s1 < e1
        assert s2 < e2
        assert e1 <= s2
        assert s2 - e1 >= 80

    # ASS cascading with 10ms quantization
    result_ass = enforce_min_gap(
        [cue(1000, 1005), cue(1020, 1050), cue(1070, 2000)],
        min_gap_ms=80,
        step_ms=10,
        is_ass=True,
    )
    for (s1, e1), (s2, e2) in zip(result_ass, result_ass[1:]):
        assert s1 < e1
        assert s2 - e1 >= 80
    assert result_ass[1][0] % 10 == 0
    assert result_ass[1][1] % 10 == 0
    assert result_ass[2][0] % 10 == 0

    # Pre-existing untouched overlaps remain untouched by enforce_min_gap
    pre_overlap = enforce_min_gap([cue(1000, 3000), cue(2000, 4000)], min_gap_ms=80)
    assert pre_overlap == [(1000, 3000), (2000, 4000)]
