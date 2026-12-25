"""Pure-logic tests for the libmpv video player widget.

These tests deliberately avoid instantiating :class:`VideoPlayerWidget` (which
needs GTK4, libmpv and a display). They cover the framework-independent helpers
that were refactored out of the class: codec-family mapping, track-list
parsing, mpv-id -> list-position resolution, the PyAV stream mapping, time
formatting, the subtitle-scale and waveform preference persistence, frame
stepping and the timeline peaks handoff.
"""

import types

import pytest

pytest.importorskip("gi")
pytest.importorskip("mpv")

try:
    from gsub import resources

    resources.register_resources()
    from gsub.widgets.video_player import (
        VideoPlayerWidget,
        _extract_end_file_error,
        _family_matches,
        _mpv_codec_family,
    )
except Exception as exc:  # pragma: no cover - depends on GTK/libmpv stack
    pytest.skip(
        f"video_player module not importable in this environment: {exc}",
        allow_module_level=True,
    )


class _FakeTrack:
    """Minimal stand-in for ``extractors.SubtitleTrack``."""

    def __init__(self, index, codec_family, language=None):
        self.index = index
        self.codec_family = codec_family
        self.language = language


class _FakeAudioStream:
    """Minimal stand-in for ``extractors.AudioTrack``."""

    def __init__(self, index, codec=None, language=None):
        self.index = index
        self.codec = codec
        self.language = language


@pytest.mark.unit
class TestCodecFamilyHelpers:
    def test_mpv_codec_family_known(self):
        assert _mpv_codec_family("ass") == "ass"
        assert _mpv_codec_family("ssa") == "ssa"
        assert _mpv_codec_family("subrip") == "srt"
        assert _mpv_codec_family("srt") == "srt"
        assert _mpv_codec_family("text") == "srt"
        assert _mpv_codec_family("mov_text") == "srt"
        assert _mpv_codec_family("webvtt") == "vtt"

    def test_mpv_codec_family_case_insensitive(self):
        assert _mpv_codec_family("SubRip") == "srt"
        assert _mpv_codec_family("ASS") == "ass"

    def test_mpv_codec_family_unknown(self):
        assert _mpv_codec_family("hdmv_pgs_subtitle") is None
        assert _mpv_codec_family(None) is None
        assert _mpv_codec_family("") is None

    def test_family_matches(self):
        assert _family_matches("ass", "ass")
        assert _family_matches("ass", "ssa")
        assert _family_matches("ssa", "ass")
        assert _family_matches("srt", "srt")
        assert not _family_matches("srt", "ass")
        assert not _family_matches("ass", None)
        assert not _family_matches(None, "srt")


@pytest.mark.unit
class TestFormatTime:
    def test_less_than_hour(self):
        assert VideoPlayerWidget._format_time(0) == "0:00.000"
        assert VideoPlayerWidget._format_time(65) == "1:05.000"
        assert VideoPlayerWidget._format_time(5.5) == "0:05.500"

    def test_at_least_one_hour(self):
        assert VideoPlayerWidget._format_time(3661) == "1:01:01.000"
        assert VideoPlayerWidget._format_time(7325) == "2:02:05.000"

    def test_fractional_truncated(self):
        assert VideoPlayerWidget._format_time(59.9) == "0:59.900"
        assert VideoPlayerWidget._format_time(59.9994) == "0:59.999"

    def test_rounding_cascades_to_next_second(self):
        assert VideoPlayerWidget._format_time(59.9999) == "1:00.000"
        assert VideoPlayerWidget._format_time(3599.99999) == "1:00:00.000"


@pytest.mark.unit
class TestParseTracks:
    @staticmethod
    def _track(tid, ttype, **kw):
        d = {"id": tid, "type": ttype}
        d.update(kw)
        return d

    def test_separates_audio_and_sub(self):
        tracks = [
            self._track(1, "video"),
            self._track(2, "audio", title="Eng", lang="eng", codec="aac"),
            self._track(3, "sub", title="Sub", lang="eng", codec="ass"),
            self._track(4, "sub", external=True, codec="ass"),  # editor doc
        ]
        audio, sub = VideoPlayerWidget._parse_tracks(tracks)
        assert len(audio) == 1
        assert audio[0]["id"] == 2
        assert audio[0]["index"] == 2
        assert audio[0]["language"] == "eng"
        # external subtitle excluded
        assert len(sub) == 1
        assert sub[0]["id"] == 3
        assert sub[0]["extractable"] is True
        assert "external" not in sub[0]

    def test_marks_bitmap_sub_not_extractable(self):
        tracks = [
            self._track(1, "sub", codec="hdmv_pgs_subtitle"),
            self._track(2, "sub", codec="webvtt"),
        ]
        _audio, sub = VideoPlayerWidget._parse_tracks(tracks)
        assert sub[0]["extractable"] is False
        assert sub[1]["extractable"] is True

    def test_empty_list(self):
        assert VideoPlayerWidget._parse_tracks([]) == ([], [])


@pytest.mark.unit
class TestSubtitleTrackPos:
    def test_resolve_by_id(self):
        tracks = [{"id": 11, "index": 11}, {"id": 12, "index": 12}]
        assert VideoPlayerWidget._subtitle_track_pos(tracks, 12) == 1

    def test_resolve_by_index(self):
        # index fallback when id does not match
        tracks = [{"id": 11, "index": 5}, {"id": 12, "index": 6}]
        assert VideoPlayerWidget._subtitle_track_pos(tracks, 6) == 1

    def test_no_match(self):
        tracks = [{"id": 11, "index": 11}]
        assert VideoPlayerWidget._subtitle_track_pos(tracks, 99) is None


@pytest.mark.unit
class TestBuildPyavMapping:
    @staticmethod
    def _mpv_sub(tid, codec, lang=None):
        return {"id": tid, "type": "sub", "codec": codec, "lang": lang}

    def test_positional_match(self, monkeypatch):
        mpv_subs = [self._mpv_sub(1, "ass"), self._mpv_sub(2, "subrip")]
        pyav = [_FakeTrack(0, "ass", "eng"), _FakeTrack(1, "srt", "eng")]
        monkeypatch.setattr(
            "gsub.widgets.video_player.list_subtitle_tracks",
            lambda path: pyav,
        )
        mapping = VideoPlayerWidget._build_pyav_mapping(mpv_subs, "/x.mkv")
        assert mapping == {0: pyav[0], 1: pyav[1]}

    def test_language_fallback_when_positions_disagree(self, monkeypatch):
        # mpv reports tracks in a different order than the container.
        mpv_subs = [
            self._mpv_sub(1, "ass", "jpn"),
            self._mpv_sub(2, "subrip", "eng"),
        ]
        pyav = [_FakeTrack(0, "srt", "eng"), _FakeTrack(1, "ass", "jpn")]
        monkeypatch.setattr(
            "gsub.widgets.video_player.list_subtitle_tracks",
            lambda path: pyav,
        )
        mapping = VideoPlayerWidget._build_pyav_mapping(mpv_subs, "/x.mkv")
        # position 0 (jpn/ass) maps to pyav[1]; position 1 (eng/srt) -> pyav[0]
        assert mapping[0] is pyav[1]
        assert mapping[1] is pyav[0]

    def test_codec_family_fallback_without_language(self, monkeypatch):
        mpv_subs = [self._mpv_sub(1, "ass")]
        pyav = [_FakeTrack(0, "ass")]
        monkeypatch.setattr(
            "gsub.widgets.video_player.list_subtitle_tracks",
            lambda path: pyav,
        )
        mapping = VideoPlayerWidget._build_pyav_mapping(mpv_subs, "/x.mkv")
        assert mapping == {0: pyav[0]}

    def test_empty_mpv_tracks(self, monkeypatch):
        monkeypatch.setattr(
            "gsub.widgets.video_player.list_subtitle_tracks",
            lambda path: [_FakeTrack(0, "ass")],
        )
        assert VideoPlayerWidget._build_pyav_mapping([], "/x.mkv") == {}

    def test_missing_stream_position_falls_back(self, monkeypatch):
        # mpv has two subs, container has only one (a stream is missing).
        mpv_subs = [self._mpv_sub(1, "ass"), self._mpv_sub(2, "subrip")]
        pyav = [_FakeTrack(0, "ass", "eng")]
        monkeypatch.setattr(
            "gsub.widgets.video_player.list_subtitle_tracks",
            lambda path: pyav,
        )
        mapping = VideoPlayerWidget._build_pyav_mapping(mpv_subs, "/x.mkv")
        # positional match for pos 0; pos 1 has no container stream -> no match.
        assert mapping == {0: pyav[0]}
        assert 1 not in mapping

    def test_listing_error_returns_empty(self, monkeypatch):
        def boom(path):
            raise RuntimeError("ffmpeg missing")

        monkeypatch.setattr(
            "gsub.widgets.video_player.list_subtitle_tracks", boom
        )
        assert VideoPlayerWidget._build_pyav_mapping(
            [self._mpv_sub(1, "ass")], "/x.mkv"
        ) == {}

    def test_mixed_bitmap_and_ass_tracks_do_not_map_bitmap_to_text(self, monkeypatch):
        # mpv reports a PGS bitmap track at pos 0 and an ASS text track at pos 1.
        # PyAV only lists text subtitle tracks, so pyav[0] is the ASS track.
        mpv_subs = [
            self._mpv_sub(1, "hdmv_pgs_subtitle", "eng"),
            self._mpv_sub(2, "ass", "eng"),
        ]
        pyav = [_FakeTrack(3, "ass", "eng")]
        monkeypatch.setattr(
            "gsub.widgets.video_player.list_subtitle_tracks",
            lambda path: pyav,
        )
        mapping = VideoPlayerWidget._build_pyav_mapping(mpv_subs, "/x.mkv")
        assert 0 not in mapping
        assert mapping == {1: pyav[0]}


@pytest.mark.unit
class TestBuildPyavAudioMap:
    """Mirrors TestBuildPyavMapping for the audio stream mapping."""

    @staticmethod
    def _mpv_audio(tid, codec=None, lang=None):
        return {"id": tid, "type": "audio", "codec": codec, "lang": lang}

    def test_positional_match(self, monkeypatch):
        mpv_audio = [
            self._mpv_audio(1, "aac", "eng"),
            self._mpv_audio(2, "ac3", "jpn"),
        ]
        pyav = [_FakeAudioStream(1, "aac", "eng"), _FakeAudioStream(3, "ac3", "jpn")]
        monkeypatch.setattr(
            "gsub.widgets.video_player.list_audio_streams",
            lambda path: pyav,
        )
        mapping = VideoPlayerWidget._build_pyav_audio_map(mpv_audio, "/x.mkv")
        # mpv track ids map to container stream indices, not positions.
        assert mapping == {1: 1, 2: 3}

    def test_language_fallback_when_positions_disagree(self, monkeypatch):
        # mpv reports the dubs in a different order than the container.
        mpv_audio = [
            self._mpv_audio(1, "aac", "jpn"),
            self._mpv_audio(2, "ac3", "eng"),
        ]
        pyav = [_FakeAudioStream(1, "ac3", "eng"), _FakeAudioStream(3, "aac", "jpn")]
        monkeypatch.setattr(
            "gsub.widgets.video_player.list_audio_streams",
            lambda path: pyav,
        )
        mapping = VideoPlayerWidget._build_pyav_audio_map(mpv_audio, "/x.mkv")
        assert mapping == {1: 3, 2: 1}

    def test_unmatched_track_left_out(self, monkeypatch):
        # Two mpv tracks, one container stream: only the match is mapped.
        mpv_audio = [self._mpv_audio(1, "aac"), self._mpv_audio(2, "ac3")]
        pyav = [_FakeAudioStream(1, "aac")]
        monkeypatch.setattr(
            "gsub.widgets.video_player.list_audio_streams",
            lambda path: pyav,
        )
        mapping = VideoPlayerWidget._build_pyav_audio_map(mpv_audio, "/x.mkv")
        assert mapping == {1: 1}
        assert 2 not in mapping

    def test_empty_audio_tracks(self, monkeypatch):
        monkeypatch.setattr(
            "gsub.widgets.video_player.list_audio_streams",
            lambda path: [_FakeAudioStream(0, "aac")],
        )
        assert VideoPlayerWidget._build_pyav_audio_map([], "/x.mkv") == {}

    def test_no_path_returns_empty(self):
        assert VideoPlayerWidget._build_pyav_audio_map(
            [self._mpv_audio(1, "aac")], ""
        ) == {}

    def test_listing_error_returns_empty(self, monkeypatch):
        def boom(path):
            raise RuntimeError("ffmpeg missing")

        monkeypatch.setattr(
            "gsub.widgets.video_player.list_audio_streams", boom
        )
        assert VideoPlayerWidget._build_pyav_audio_map(
            [self._mpv_audio(1, "aac")], "/x.mkv"
        ) == {}


@pytest.mark.unit
class TestSubtitleScalePreference:
    """The preference loader appends ``preferences.conf`` to the expanduser
    result, so the monkeypatch must return the *directory*."""

    @pytest.fixture
    def fake_home(self, tmp_path, monkeypatch):
        cfg_dir = tmp_path / "prefs"
        monkeypatch.setattr(
            "gsub.widgets.video_player.os.path.expanduser",
            lambda p: str(cfg_dir),
        )
        return cfg_dir

    def test_roundtrip(self, fake_home):
        VideoPlayerWidget._save_subtitle_scale_preference(0.8)
        assert VideoPlayerWidget._load_subtitle_scale_preference() == 0.8

    def test_clamped_on_load(self, fake_home):
        path = fake_home / "preferences.conf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("subtitle_scale=5.0\n")
        assert VideoPlayerWidget._load_subtitle_scale_preference() == 1.5
        path.write_text("subtitle_scale=0.1\n")
        assert VideoPlayerWidget._load_subtitle_scale_preference() == 0.5

    def test_default_when_missing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "gsub.widgets.video_player.os.path.expanduser",
            lambda p: str(tmp_path / "nope"),
        )
        assert VideoPlayerWidget._load_subtitle_scale_preference() == 1.0

    def test_malformed_line_ignored(self, fake_home):
        path = fake_home / "preferences.conf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("subtitle_scale=not-a-number\n")
        assert VideoPlayerWidget._load_subtitle_scale_preference() == 1.0

    def test_old_default_migrated(self, fake_home):
        path = fake_home / "preferences.conf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("subtitle_scale=0.75\n")
        assert VideoPlayerWidget._load_subtitle_scale_preference() == 1.0

    def test_non_default_preserved(self, fake_home):
        path = fake_home / "preferences.conf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("subtitle_scale=1.25\n")
        assert VideoPlayerWidget._load_subtitle_scale_preference() == 1.25


class _FakeMpv:
    """Records commands issued through the player's mpv handle."""

    def __init__(self):
        self.commands = []

    def command(self, name, *args):
        self.commands.append((name,) + args)


def _bare_player(mpv=None):
    """A lightweight stand-in ``self`` for the player's pure helpers.

    GObject widgets cannot be created without full initialisation, so method
    tests call the unbound function with this namespace providing exactly the
    attributes the method touches.
    """
    return types.SimpleNamespace(
        _mpv=mpv,
        _disposed=False,
        video_area=types.SimpleNamespace(queue_render=lambda: None),
    )


@pytest.mark.unit
class TestFrameStep:
    def test_forward_calls_frame_step(self):
        mpv = _FakeMpv()
        VideoPlayerWidget.frame_step(_bare_player(mpv))
        assert mpv.commands == [("frame-step",)]

    def test_back_calls_frame_back_step(self):
        mpv = _FakeMpv()
        VideoPlayerWidget.frame_step(_bare_player(mpv), back=True)
        assert mpv.commands == [("frame-back-step",)]

    def test_no_mpv_is_noop(self):
        VideoPlayerWidget.frame_step(_bare_player(None))  # must not raise


@pytest.mark.unit
class TestRegionsFromDocument:
    def test_none_document(self):
        assert VideoPlayerWidget._regions_from_document(None) == []

    def test_entries_converted_to_seconds_with_position(self):
        from gsub.models import SubtitleEntry, TimeCode

        doc = type("D", (), {})()
        doc.entries = [
            SubtitleEntry(
                1,
                TimeCode.from_milliseconds(500),
                TimeCode.from_milliseconds(2000),
                "a",
            ),
            SubtitleEntry(
                2,
                TimeCode.from_milliseconds(2500),
                TimeCode.from_milliseconds(5000),
                "b",
            ),
        ]
        regions = VideoPlayerWidget._regions_from_document(doc)
        assert regions == [(0.5, 2.0, 0), (2.5, 5.0, 1)]

    def test_inverted_entries_dropped(self):
        from gsub.models import SubtitleEntry, TimeCode

        doc = type("D", (), {})()
        doc.entries = [
            SubtitleEntry(1, TimeCode.from_milliseconds(2000),
                          TimeCode.from_milliseconds(2000), "zero"),
            SubtitleEntry(2, TimeCode.from_milliseconds(3000),
                          TimeCode.from_milliseconds(1000), "inverted"),
        ]
        assert VideoPlayerWidget._regions_from_document(doc) == []


@pytest.mark.unit
class TestRegionSignalsDeclared:
    def test_player_declares_region_signals(self):
        from gi.repository import GObject

        assert GObject.signal_lookup("region-adjusted", VideoPlayerWidget) != 0
        assert GObject.signal_lookup("regions-adjusted", VideoPlayerWidget) != 0
        assert GObject.signal_lookup("region-selected", VideoPlayerWidget) != 0
        assert GObject.signal_lookup("region-created", VideoPlayerWidget) != 0
        assert GObject.signal_lookup("media-error", VideoPlayerWidget) != 0


@pytest.mark.unit
class TestV9PlayerHelpers:
    def test_extract_end_file_error(self):
        assert _extract_end_file_error(None) is None
        assert _extract_end_file_error({"reason": "eof"}) is None
        assert "decode" in _extract_end_file_error({"reason": "error"}).lower()
        assert "bad" in _extract_end_file_error(
            {"reason": "error", "file_error": "bad stream"}
        )

    def test_vtt_temp_sub_suffix_and_rewrite(self, tmp_path):
        from gsub.models import SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode

        doc = SubtitleDocument(
            format=SubtitleFormat.VTT,
            entries=[
                SubtitleEntry(
                    1,
                    TimeCode.from_milliseconds(0),
                    TimeCode.from_milliseconds(1000),
                    "Hello VTT",
                )
            ],
        )
        out = tmp_path / "sub.vtt"
        player = types.SimpleNamespace(document=doc, _temp_sub_path=str(out))
        assert VideoPlayerWidget._subtitle_suffix(player) == ".vtt"
        VideoPlayerWidget._rewrite_temp_sub(player)
        content = out.read_text(encoding="utf-8")
        assert content.startswith("WEBVTT")
        assert "Hello VTT" in content

    def test_regions_from_document_skips_comments(self):
        from gsub.models import SubtitleEntry, TimeCode

        doc = type("D", (), {})()
        doc.entries = [
            SubtitleEntry(
                1, TimeCode.from_milliseconds(0), TimeCode.from_milliseconds(1000),
                "comment", is_comment=True,
            ),
            SubtitleEntry(
                2, TimeCode.from_milliseconds(2000), TimeCode.from_milliseconds(3000),
                "dialogue", is_comment=False,
            ),
        ]
        assert VideoPlayerWidget._regions_from_document(doc) == [(2.0, 3.0, 1)]

    def test_volume_preferences_roundtrip(self, tmp_path, monkeypatch):
        cfg_dir = tmp_path / "prefs"
        monkeypatch.setattr(
            "gsub.widgets.video_player.os.path.expanduser",
            lambda p: str(cfg_dir),
        )
        VideoPlayerWidget._save_volume_preferences(0.65, True)
        vol, muted = VideoPlayerWidget._load_volume_preferences()
        assert vol == pytest.approx(0.65)
        assert muted is True

    def test_update_tracks_syncs_selected_audio_unless_explicitly_muted(self):
        track_list = [
            {"id": 1, "type": "audio", "codec": "aac", "selected": True},
            {"id": 2, "type": "audio", "codec": "ac3", "selected": False},
        ]
        player = types.SimpleNamespace(
            _disposed=False,
            _mpv=None,
            _mpv_track_list=[],
            _audio_tracks=[],
            _subtitle_tracks=[],
            _current_audio_track=-1,
            _current_subtitle_track=-1,
            _audio_muted_explicitly=False,
            _tracks_detected=False,
            _tracks_ready_emitted=True,
            _editor_sub_id=None,
            _temp_sub_path=None,
            document=None,
            _parse_tracks=VideoPlayerWidget._parse_tracks,
            _schedule_pyav_mapping=lambda: None,
            emit=lambda *a: None,
        )
        VideoPlayerWidget._update_tracks(player, track_list)
        assert player._current_audio_track == 1

        # When muted explicitly, stay -1.
        player._current_audio_track = -1
        player._audio_muted_explicitly = True
        VideoPlayerWidget._update_tracks(player, track_list)
        assert player._current_audio_track == -1


@pytest.mark.unit
class TestApplyWaveformResult:
    class _FakeTimeline:
        def __init__(self):
            self.set_peaks_calls = []
            self.draws = 0

        def set_peaks(self, peaks, pps):
            self.set_peaks_calls.append((peaks, pps))

        def queue_draw(self):
            self.draws += 1

    def test_result_handed_to_widget(self):
        timeline = self._FakeTimeline()
        VideoPlayerWidget._apply_waveform_result(timeline, ([(-1, 1)], 100.0))
        assert timeline.set_peaks_calls == [([(-1, 1)], 100.0)]
        assert timeline.draws == 1

    def test_none_leaves_waveform_empty(self):
        timeline = self._FakeTimeline()
        VideoPlayerWidget._apply_waveform_result(timeline, None)
        assert timeline.set_peaks_calls == []
        assert timeline.draws == 0


class _FakeWaveformToggle:
    def __init__(self, active):
        self._active = active

    def get_active(self):
        return self._active


class _FakeWaveformTimeline:
    def __init__(self):
        self.clear_peaks_calls = 0

    def clear_peaks(self):
        self.clear_peaks_calls += 1


class _RecordingLoader:
    """Stands in for WaveformLoader; records starts and cancels."""

    instances = []

    def __init__(self, cache_dir=None, max_disk_cache_bytes=None):
        self.cache_dir = cache_dir
        self.max_disk_cache_bytes = max_disk_cache_bytes
        self.starts = []
        self.cancelled = False
        _RecordingLoader.instances.append(self)

    def start(self, path, duration_hint=None, stream_index=None):
        self.starts.append((path, duration_hint, stream_index))

    def cancel(self):
        self.cancelled = True


class _WaveformPlayerSelf:
    """Minimal stand-in ``self`` for the player's waveform helpers.

    The real methods are attached as plain functions so they bind to this
    object, letting the selection/restart logic run without a GTK widget.
    """

    _live_track_list = VideoPlayerWidget._live_track_list
    _selected_audio_track_id = VideoPlayerWidget._selected_audio_track_id
    _resolve_waveform_stream_index = VideoPlayerWidget._resolve_waveform_stream_index
    _audio_mapping_ready = VideoPlayerWidget._audio_mapping_ready
    _cancel_waveform_loader = VideoPlayerWidget._cancel_waveform_loader
    _poll_waveform_loader = VideoPlayerWidget._poll_waveform_loader
    _restart_waveform_load = VideoPlayerWidget._restart_waveform_load
    _start_waveform_load = VideoPlayerWidget._start_waveform_load
    _on_audio_track_changed = VideoPlayerWidget._on_audio_track_changed

    def __init__(self, mpv=None, toggle_active=True, current_audio=-1,
                 track_list=None, audio_map=None, pyav_video_path="/x.mkv",
                 probe_done=True, audio_tracks=None):
        self._mpv = mpv
        self._mpv_track_list = track_list or []
        self._video_path = "/x.mkv"
        self._duration = 10.0
        self._disposed = False
        self._pending_load_path = None
        self._current_audio_track = current_audio
        self._audio_tracks = (
            audio_tracks
            if audio_tracks is not None
            else [{"id": 1, "codec": "aac"}, {"id": 2, "codec": "ac3"}]
        )
        self._pyav_audio_map = {1: 1, 2: 3} if audio_map is None else audio_map
        self._pyav_video_path = pyav_video_path
        self._pyav_probe_done = probe_done
        self.waveform_toggle = _FakeWaveformToggle(toggle_active)
        self._timeline = _FakeWaveformTimeline()
        self._waveform_loader = None
        self._waveform_poll_id = None
        self.video_area = types.SimpleNamespace(queue_render=lambda: None)


@pytest.mark.unit
class TestWaveformStreamResolution:
    def test_explicit_selection_wins(self):
        player = _WaveformPlayerSelf(
            current_audio=2,
            track_list=[{"type": "audio", "id": 1, "selected": True}],
        )
        assert VideoPlayerWidget._resolve_waveform_stream_index(player) == 3

    def test_mpv_default_selection_from_track_list(self):
        # No explicit pick: mpv's own selection (language heuristics) is
        # read from the live track list.
        player = _WaveformPlayerSelf(
            track_list=[{"type": "audio", "id": 2, "selected": True}],
        )
        assert VideoPlayerWidget._resolve_waveform_stream_index(player) == 3

    def test_no_selection_falls_back_to_default_stream(self):
        player = _WaveformPlayerSelf(track_list=[])
        assert VideoPlayerWidget._resolve_waveform_stream_index(player) is None

    def test_unmapped_track_falls_back_to_default_stream(self):
        player = _WaveformPlayerSelf(current_audio=7)
        assert VideoPlayerWidget._resolve_waveform_stream_index(player) is None

    def test_stale_mapping_ignored(self):
        player = _WaveformPlayerSelf(current_audio=2, pyav_video_path="/old.mkv")
        assert VideoPlayerWidget._resolve_waveform_stream_index(player) is None

    def test_no_audio_tracks(self):
        player = _WaveformPlayerSelf(audio_tracks=[])
        assert VideoPlayerWidget._resolve_waveform_stream_index(player) is None


@pytest.mark.unit
class TestWaveformStartGating:
    """The decode starts only once the mpv<->PyAV audio mapping is ready."""

    @pytest.fixture
    def fake_loader(self, monkeypatch):
        _RecordingLoader.instances = []
        monkeypatch.setattr(
            "gsub.widgets.video_player.WaveformLoader",
            _RecordingLoader,
        )
        return _RecordingLoader

    def test_starts_with_resolved_stream_when_ready(self, fake_loader):
        player = _WaveformPlayerSelf(current_audio=2)
        VideoPlayerWidget._start_waveform_load(player)
        assert len(fake_loader.instances) == 1
        assert fake_loader.instances[0].starts == [("/x.mkv", 10.0, 3)]
        assert player._timeline.clear_peaks_calls == 1

    def test_waits_while_probe_pending(self, fake_loader):
        player = _WaveformPlayerSelf(probe_done=False)
        VideoPlayerWidget._start_waveform_load(player)
        assert fake_loader.instances == []

    def test_no_start_without_audio_tracks(self, fake_loader):
        player = _WaveformPlayerSelf(audio_tracks=[])
        VideoPlayerWidget._start_waveform_load(player)
        assert fake_loader.instances == []

    def test_no_start_while_load_pending(self, fake_loader):
        player = _WaveformPlayerSelf()
        player._pending_load_path = "/x.mkv"
        VideoPlayerWidget._start_waveform_load(player)
        assert fake_loader.instances == []

    def test_no_start_when_toggle_off(self, fake_loader):
        player = _WaveformPlayerSelf(toggle_active=False)
        VideoPlayerWidget._start_waveform_load(player)
        assert fake_loader.instances == []


@pytest.mark.unit
class TestWaveformRegeneration:
    """Changing the audio track regenerates the peaks for the new stream."""

    @pytest.fixture
    def fake_loader(self, monkeypatch):
        _RecordingLoader.instances = []
        monkeypatch.setattr(
            "gsub.widgets.video_player.WaveformLoader",
            _RecordingLoader,
        )
        return _RecordingLoader

    def test_track_change_starts_loader_for_new_stream(self, fake_loader):
        mpv = types.SimpleNamespace()
        player = _WaveformPlayerSelf(mpv=mpv)
        VideoPlayerWidget.set_audio_track(player, 2)
        assert player._current_audio_track == 2
        assert mpv.aid == 2
        assert len(fake_loader.instances) == 1
        assert fake_loader.instances[0].starts == [("/x.mkv", 10.0, 3)]
        assert player._timeline.clear_peaks_calls == 1
        assert player._waveform_loader is fake_loader.instances[0]

    def test_second_change_cancels_previous_loader(self, fake_loader):
        player = _WaveformPlayerSelf()
        VideoPlayerWidget.set_audio_track(player, 1)
        first = fake_loader.instances[0]
        VideoPlayerWidget.set_audio_track(player, 2)
        assert first.cancelled is True
        assert len(fake_loader.instances) == 2
        assert fake_loader.instances[1].starts == [("/x.mkv", 10.0, 3)]

    def test_no_restart_when_waveform_disabled(self, fake_loader):
        player = _WaveformPlayerSelf(toggle_active=False)
        VideoPlayerWidget.set_audio_track(player, 2)
        assert fake_loader.instances == []
        assert player._waveform_loader is None

    def test_no_restart_while_load_pending(self, fake_loader):
        player = _WaveformPlayerSelf()
        player._pending_load_path = "/x.mkv"
        VideoPlayerWidget.set_audio_track(player, 2)
        assert fake_loader.instances == []

    def test_disable_audio_track_still_records_selection(self, fake_loader):
        mpv = types.SimpleNamespace()
        player = _WaveformPlayerSelf(mpv=mpv)
        VideoPlayerWidget.set_audio_track(player, -1)
        assert player._current_audio_track == -1
        assert mpv.aid is False
        # Restarted with the default stream (mpv selection is gone).
        assert len(fake_loader.instances) == 1
        assert fake_loader.instances[0].starts == [("/x.mkv", 10.0, None)]

    def test_disable_audio_track_works_on_real_libmpv(self, fake_loader):
        from gsub.widgets.video_player import MPV

        mpv_inst = MPV(vo="null", ao="null")
        try:
            player = _WaveformPlayerSelf(mpv=mpv_inst)
            VideoPlayerWidget.set_audio_track(player, -1)
            assert player._current_audio_track == -1
            assert player._audio_muted_explicitly is True
            assert mpv_inst.aid is False
        finally:
            mpv_inst.terminate()


@pytest.mark.unit
class TestWaveformPreference:
    """Same expanduser-directory monkeypatch pattern as the scale tests."""

    @pytest.fixture
    def fake_home(self, tmp_path, monkeypatch):
        cfg_dir = tmp_path / "prefs"
        monkeypatch.setattr(
            "gsub.widgets.video_player.os.path.expanduser",
            lambda p: str(cfg_dir),
        )
        return cfg_dir

    def test_default_off(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "gsub.widgets.video_player.os.path.expanduser",
            lambda p: str(tmp_path / "nope"),
        )
        assert VideoPlayerWidget._load_waveform_preference() is False

    def test_roundtrip(self, fake_home):
        VideoPlayerWidget._save_waveform_preference(True)
        assert VideoPlayerWidget._load_waveform_preference() is True
        VideoPlayerWidget._save_waveform_preference(False)
        assert VideoPlayerWidget._load_waveform_preference() is False

    def test_only_true_enables(self, fake_home):
        path = fake_home / "preferences.conf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("waveform_enabled=true\n")
        assert VideoPlayerWidget._load_waveform_preference() is True
        path.write_text("waveform_enabled=false\n")
        assert VideoPlayerWidget._load_waveform_preference() is False
        path.write_text("waveform_enabled=banana\n")
        assert VideoPlayerWidget._load_waveform_preference() is False

    def test_keeps_other_preferences(self, fake_home):
        path = fake_home / "preferences.conf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("subtitle_scale=1.25\n")
        VideoPlayerWidget._save_waveform_preference(True)
        assert "subtitle_scale=1.25" in path.read_text()
        assert "waveform_enabled=true" in path.read_text()


@pytest.mark.unit
class TestEditorSubSyncAndDebounce:
    def test_sync_editor_sub_skips_when_no_video_loaded(self, monkeypatch):
        from gsub.models import SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode

        doc = SubtitleDocument(
            format=SubtitleFormat.ASS,
            entries=[
                SubtitleEntry(
                    1,
                    TimeCode.from_milliseconds(0),
                    TimeCode.from_milliseconds(1000),
                    "hello",
                )
            ],
        )
        added = []
        mpv = types.SimpleNamespace(sub_add=lambda *args: added.append(args))
        player = types.SimpleNamespace(
            _mpv=mpv,
            _disposed=False,
            _video_path=None,
            _pending_load_path=None,
            document=doc,
            _temp_sub_path=None,
        )
        VideoPlayerWidget._sync_editor_sub(player)
        assert player._temp_sub_path is None
        assert added == []

    def test_sync_editor_sub_skips_while_video_load_deferred(self):
        from gsub.models import SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode

        doc = SubtitleDocument(
            format=SubtitleFormat.SRT,
            entries=[
                SubtitleEntry(
                    1,
                    TimeCode.from_milliseconds(0),
                    TimeCode.from_milliseconds(1000),
                    "hello",
                )
            ],
        )
        added = []
        mpv = types.SimpleNamespace(sub_add=lambda *args: added.append(args))
        player = types.SimpleNamespace(
            _mpv=mpv,
            _disposed=False,
            _video_path="/movie.mkv",
            _pending_load_path="/movie.mkv",
            document=doc,
            _temp_sub_path=None,
        )
        VideoPlayerWidget._sync_editor_sub(player)
        assert player._temp_sub_path is None
        assert added == []

    def test_queue_subtitle_redraw_uses_longer_debounce_for_heavy_docs(self, monkeypatch):
        from gsub.widgets import video_player as vp_mod

        scheduled = []
        monkeypatch.setattr(
            vp_mod.GLib,
            "timeout_add",
            lambda delay, cb: (scheduled.append(delay), len(scheduled))[1],
        )
        monkeypatch.setattr(vp_mod.GLib, "source_remove", lambda _src: None)

        player = types.SimpleNamespace(
            _disposed=False,
            _redraw_source=None,
            document=types.SimpleNamespace(entries=[None] * 100),
            _do_subtitle_redraw=lambda: False,
        )
        VideoPlayerWidget.queue_subtitle_redraw(player)
        assert scheduled[-1] == vp_mod._DEBOUNCE_MS

        player.document = types.SimpleNamespace(
            entries=[None] * (vp_mod._HEAVY_ENTRY_THRESHOLD + 1)
        )
        VideoPlayerWidget.queue_subtitle_redraw(player)
        assert scheduled[-1] == vp_mod._HEAVY_DEBOUNCE_MS


@pytest.mark.unit
class TestLivePreferenceSetters:
    @pytest.fixture
    def fake_home(self, tmp_path, monkeypatch):
        cfg_dir = tmp_path / "prefs"
        monkeypatch.setattr(
            "gsub.widgets.video_player.os.path.expanduser",
            lambda p: str(cfg_dir),
        )
        return cfg_dir

    def test_set_waveform_cache_max_mb_passes_bytes_to_loader(self, monkeypatch):
        _RecordingLoader.instances = []
        monkeypatch.setattr(
            "gsub.widgets.video_player.WaveformLoader",
            _RecordingLoader,
        )
        player = _WaveformPlayerSelf(current_audio=2)
        VideoPlayerWidget.set_waveform_cache_max_mb(player, 4)
        assert player._waveform_cache_max_bytes == 10 * 1024 * 1024
        VideoPlayerWidget.set_waveform_cache_max_mb(player, 250)
        assert player._waveform_cache_max_bytes == 250 * 1024 * 1024

        VideoPlayerWidget._start_waveform_load(player)
        assert len(_RecordingLoader.instances) == 1
        assert (
            _RecordingLoader.instances[0].max_disk_cache_bytes
            == 250 * 1024 * 1024
        )

    def test_set_volume_updates_widgets_mpv_and_prefs(self, fake_home):
        mpv = types.SimpleNamespace(volume=100.0, mute=False)

        class _FakeScale:
            def __init__(self):
                self.value = 1.0

            def set_value(self, v):
                self.value = v

        class _FakeMuteBtn:
            def __init__(self):
                self.active = False
                self.icon = None

            def get_active(self):
                return self.active

            def set_active(self, a):
                self.active = a

            def set_icon_name(self, name):
                self.icon = name

        player = types.SimpleNamespace(
            _mpv=mpv,
            _volume=1.0,
            _muted=False,
            _syncing_volume=False,
            volume_scale=_FakeScale(),
            mute_button=_FakeMuteBtn(),
        )
        VideoPlayerWidget.set_volume(player, 0.4, muted=True)
        assert player._volume == pytest.approx(0.4)
        assert player._muted is True
        assert player.volume_scale.value == pytest.approx(0.4)
        assert player.mute_button.active is True
        assert player.mute_button.icon == "audio-volume-muted-symbolic"
        assert mpv.volume == pytest.approx(40.0)
        assert mpv.mute is True
        assert VideoPlayerWidget._load_volume_preferences() == (pytest.approx(0.4), True)

        # Safe when _mpv is None and widgets are missing.
        unbuilt = types.SimpleNamespace(_mpv=None)
        VideoPlayerWidget.set_volume(unbuilt, 0.8, muted=False)
        assert unbuilt._volume == pytest.approx(0.8)
        assert unbuilt._muted is False
        assert VideoPlayerWidget._load_volume_preferences() == (pytest.approx(0.8), False)

    def test_set_waveform_enabled_safe_when_unbuilt(self, fake_home):
        unbuilt = types.SimpleNamespace(_mpv=None, _timeline=None)
        VideoPlayerWidget.set_waveform_enabled(unbuilt, True)
        assert VideoPlayerWidget._load_waveform_preference() is True

        class _FakeToggle:
            def __init__(self):
                self.active = False

            def get_active(self):
                return self.active

            def set_active(self, val):
                self.active = val

        toggle = _FakeToggle()
        partial = types.SimpleNamespace(_mpv=None, _timeline=None, waveform_toggle=toggle)
        VideoPlayerWidget.set_waveform_enabled(partial, True)
        assert toggle.active is True
        assert VideoPlayerWidget._load_waveform_preference() is True

    def test_set_subtitle_scale_clamps_and_updates_slider_mpv_and_prefs(self, fake_home):
        mpv = types.SimpleNamespace(sub_scale=1.0)

        class _FakeSlider:
            def __init__(self):
                self.value = 1.0

            def set_value(self, v):
                self.value = v

        player = types.SimpleNamespace(
            _mpv=mpv,
            _syncing_subtitle_scale=False,
            subtitle_scale_slider=_FakeSlider(),
        )
        VideoPlayerWidget.set_subtitle_scale(player, 2.5)
        assert player.subtitle_scale_slider.value == pytest.approx(1.5)
        assert mpv.sub_scale == pytest.approx(1.5)
        assert VideoPlayerWidget._load_subtitle_scale_preference() == pytest.approx(1.5)

        # Safe when _mpv is None and slider is uninitialized.
        unbuilt = types.SimpleNamespace(_mpv=None)
        VideoPlayerWidget.set_subtitle_scale(unbuilt, 0.2)
        assert VideoPlayerWidget._load_subtitle_scale_preference() == pytest.approx(0.5)


@pytest.mark.unit
class TestReviewFixesAndLifecycle:
    def test_sync_editor_sub_preserves_embedded_subtitle_track(self, tmp_path):
        from gsub.models import SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode

        doc = SubtitleDocument(
            format=SubtitleFormat.SRT,
            entries=[
                SubtitleEntry(
                    1,
                    TimeCode.from_milliseconds(0),
                    TimeCode.from_milliseconds(1000),
                    "Editor cue",
                )
            ],
        )
        added = []
        mpv = types.SimpleNamespace(
            sid=2,
            sub_scale=1.0,
            track_list=[],
            sub_add=lambda path, flag="select": added.append((path, flag)),
            sub_remove=lambda _sid: None,
        )
        temp_sub = str(tmp_path / "ed.srt")
        player = types.SimpleNamespace(
            _mpv=mpv,
            _disposed=False,
            _video_path="/movie.mkv",
            _pending_load_path=None,
            _current_subtitle_track=2,
            _editor_sub_id=None,
            _temp_sub_path=temp_sub,
            _mpv_track_list=[],
            document=doc,
            video_area=types.SimpleNamespace(queue_render=lambda: None),
        )
        player._subtitle_suffix = lambda: ".srt"
        player._rewrite_temp_sub = lambda: VideoPlayerWidget._rewrite_temp_sub(player)
        player._remove_editor_sub = lambda remove_temp=False: None
        player._resolve_editor_sub_id = lambda: setattr(player, "_editor_sub_id", 9)
        player._select_editor_sub = lambda: VideoPlayerWidget._select_editor_sub(player)
        player._load_subtitle_scale_preference = lambda: 1.0

        VideoPlayerWidget._sync_editor_sub(player)
        assert added == [(temp_sub, "auto")]
        assert mpv.sid == 2

        # When no embedded track is active, "select" is used as before.
        added.clear()
        player._current_subtitle_track = -1
        VideoPlayerWidget._sync_editor_sub(player)
        assert added == [(temp_sub, "select")]
        assert mpv.sid == 9

    def test_report_media_error_ignores_stale_generation(self):
        revealed = []
        emitted = []
        banner = types.SimpleNamespace(
            title="",
            set_title=lambda t: setattr(banner, "title", t),
            set_revealed=lambda v: revealed.append(v),
        )
        player = types.SimpleNamespace(
            _disposed=False,
            _media_generation=3,
            media_error_banner=banner,
            emit=lambda *a: emitted.append(a),
        )
        VideoPlayerWidget._report_media_error(player, "old error", media_generation=2)
        assert revealed == []
        assert emitted == []

        VideoPlayerWidget._report_media_error(player, "new error", media_generation=3)
        assert banner.title == "new error"
        assert revealed == [True]
        assert emitted == [("media-error", "new error")]

    def test_load_video_clears_pyav_track_map_and_aborts_on_loadfile_error(self, monkeypatch):
        from gsub.widgets import video_player as vp_mod

        calls = []
        monkeypatch.setattr(
            VideoPlayerWidget,
            "_start_font_extraction",
            lambda self, path, gen: calls.append(("fonts", path, gen)),
        )
        monkeypatch.setattr(vp_mod.GLib, "idle_add", lambda cb, *a, **kw: calls.append(("idle", cb)))

        def boom(_path):
            raise RuntimeError("corrupt container")

        mpv = types.SimpleNamespace(loadfile=boom, pause=False, sid=1, sub_fonts_dir="")
        errors = []
        player = types.SimpleNamespace(
            _mpv=mpv,
            _disposed=False,
            _video_path="/old.mkv",
            _pending_load_path=None,
            _media_generation=1,
            _pyav_track_map={0: "stale"},
            _pyav_audio_map={1: 1},
            _pyav_probe_done=True,
            _timeline=types.SimpleNamespace(
                set_duration=lambda _d: None, set_position=lambda _p: None
            ),
            document=None,
            video_area=types.SimpleNamespace(
                get_realized=lambda: True, queue_render=lambda: None
            ),
            _stop_waveform_load=lambda: calls.append(("stop_wave",)),
            _sync_editor_sub=lambda: calls.append(("sync_sub",)),
            _start_waveform_load=lambda: calls.append(("start_wave",)),
            emit=lambda *a: errors.append(a),
        )
        VideoPlayerWidget.load_video(player, "/broken.mkv")
        assert player._pyav_track_map == {}
        assert player._pyav_audio_map == {}
        assert ("fonts", "/broken.mkv", 2) not in calls
        assert ("sync_sub",) not in calls
        assert ("start_wave",) not in calls
        assert any(e[0] == "media-error" and "corrupt container" in e[1] for e in errors)

    def test_load_video_starts_font_extraction_after_loadfile(self, monkeypatch):
        from gsub.widgets import video_player as vp_mod

        order = []
        monkeypatch.setattr(
            VideoPlayerWidget,
            "_start_font_extraction",
            lambda self, path, gen: order.append(("fonts", path, gen)),
        )
        monkeypatch.setattr(vp_mod.GLib, "idle_add", lambda cb, *a, **kw: None)

        mpv = types.SimpleNamespace(
            loadfile=lambda path: order.append(("loadfile", path)),
            pause=False,
            sid=1,
            sub_fonts_dir="",
        )
        player = types.SimpleNamespace(
            _mpv=mpv,
            _disposed=False,
            _video_path=None,
            _pending_load_path=None,
            _media_generation=0,
            _timeline=types.SimpleNamespace(
                set_duration=lambda _d: None, set_position=lambda _p: None
            ),
            document=None,
            video_area=types.SimpleNamespace(
                get_realized=lambda: True, queue_render=lambda: None
            ),
            _stop_waveform_load=lambda: None,
            _sync_editor_sub=lambda: order.append(("sync_sub",)),
            _start_waveform_load=lambda: order.append(("start_wave",)),
        )
        VideoPlayerWidget.load_video(player, "/good.mkv")
        assert order[:2] == [("loadfile", "/good.mkv"), ("fonts", "/good.mkv", 1)]

    def test_font_extraction_worker_cleans_up_immediately_when_disposed_or_stale(
        self, tmp_path, monkeypatch
    ):
        from gsub.widgets import video_player as vp_mod

        font_dir = tmp_path / "gsub_fonts_stale"
        font_dir.mkdir()
        cleaned = []
        idle_scheduled = []

        monkeypatch.setattr(
            vp_mod, "extract_mkv_fonts", lambda _p: (str(font_dir), ["font.ttf"])
        )
        monkeypatch.setattr(vp_mod, "cleanup_font_dir", lambda d: cleaned.append(d))
        monkeypatch.setattr(
            vp_mod.GLib, "idle_add", lambda cb, *a: idle_scheduled.append(cb)
        )

        class _SyncThread:
            def __init__(self, target, daemon=True):
                self._target = target

            def start(self):
                self._target()

        monkeypatch.setattr(vp_mod.threading, "Thread", _SyncThread)

        player = types.SimpleNamespace(
            _disposed=True,
            _media_generation=1,
            _video_path="/a.mkv",
        )
        VideoPlayerWidget._start_font_extraction(player, "/a.mkv", 1)
        assert cleaned == [str(font_dir)]
        assert idle_scheduled == []

        # Also cleans up when media generation moved on before worker returned.
        cleaned.clear()
        player = types.SimpleNamespace(
            _disposed=False,
            _media_generation=2,
            _video_path="/b.mkv",
        )
        VideoPlayerWidget._start_font_extraction(player, "/a.mkv", 1)
        assert cleaned == [str(font_dir)]
        assert idle_scheduled == []

    def test_set_subtitle_visibility_syncs_toggle_button(self, monkeypatch):
        from gsub.widgets import video_player as vp_mod

        monkeypatch.setattr(vp_mod.GLib, "idle_add", lambda cb, *a: None)
        toggled_calls = []

        class _FakeToggle:
            def __init__(self):
                self.active = True

            def get_active(self):
                return self.active

            def set_active(self, val):
                self.active = val
                # Simulate GTK firing the toggled signal immediately.
                VideoPlayerWidget.on_sub_visibility_toggled(player, self)
                toggled_calls.append(val)

        mpv = types.SimpleNamespace(sub_visibility=True)
        btn = _FakeToggle()
        player = types.SimpleNamespace(
            _mpv=mpv,
            _syncing_sub_visibility=False,
            sub_visibility_button=btn,
            video_area=types.SimpleNamespace(queue_render=lambda: None),
        )
        player.set_subtitle_visibility = (
            lambda v: VideoPlayerWidget.set_subtitle_visibility(player, v)
        )
        VideoPlayerWidget.set_subtitle_visibility(player, False)
        assert btn.active is False
        assert mpv.sub_visibility is False
        assert toggled_calls == [False]
        assert player._syncing_sub_visibility is False

    def test_on_volume_changed_debounces_preference_writes_and_flushes_on_unrealize(
        self, monkeypatch
    ):
        from gsub.widgets import video_player as vp_mod

        timers = {}
        removed = []
        next_id = [0]

        def fake_timeout(_ms, cb, *args):
            next_id[0] += 1
            timers[next_id[0]] = (cb, args)
            return next_id[0]

        def fake_remove(src):
            removed.append(src)
            timers.pop(src, None)

        monkeypatch.setattr(vp_mod.GLib, "timeout_add", fake_timeout)
        monkeypatch.setattr(vp_mod.GLib, "source_remove", fake_remove)

        saves = []
        mpv = types.SimpleNamespace(volume=100.0, terminate=lambda: None)
        player = types.SimpleNamespace(
            _mpv=mpv,
            _volume=1.0,
            _muted=False,
            _syncing_volume=False,
            _volume_save_source=None,
            _disposed=False,
            _redraw_source=None,
            _render_ctx=None,
            _temp_sub_path=None,
            _save_volume_preferences=lambda v, m: saves.append((v, m)),
            clear_cue_playback=lambda pause=True: True,
            _cancel_waveform_loader=lambda: None,
        )

        for val in (0.9, 0.8, 0.7, 0.55):
            scale = types.SimpleNamespace(get_value=lambda v=val: v)
            VideoPlayerWidget._on_volume_changed(player, scale)

        # Zero synchronous disk writes during rapid slider drag; only 1 timer active.
        assert saves == []
        assert len(timers) == 1
        assert len(removed) == 3
        assert mpv.volume == pytest.approx(55.0)

        # Firing the debounced timer persists once with the latest volume.
        cb, args = next(iter(timers.values()))
        cb(*args)
        assert saves == [(pytest.approx(0.55), False)]
        assert player._volume_save_source is None

        # Pending debounced write is flushed immediately on widget unrealize.
        saves.clear()
        scale = types.SimpleNamespace(get_value=lambda: 0.3)
        VideoPlayerWidget._on_volume_changed(player, scale)
        assert saves == []
        VideoPlayerWidget._on_widget_unrealize(player, None)
        assert saves == [(pytest.approx(0.3), False)]
        assert player._volume_save_source is None

    def test_refresh_timeline_regions_uses_lazy_label_provider_without_eager_scan(
        self, monkeypatch
    ):
        from gsub.models import SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode
        from gsub.widgets import video_player as vp_mod

        strip_calls = []
        real_visible = vp_mod._visible_text

        def spy_visible(text, fmt):
            strip_calls.append(text)
            return real_visible(text, fmt)

        monkeypatch.setattr(vp_mod, "_visible_text", spy_visible)

        entries = [
            SubtitleEntry(
                i + 1,
                TimeCode.from_milliseconds(i * 100),
                TimeCode.from_milliseconds(i * 100 + 80),
                f"{{\\i1}}Line {i}{{\\i0}}",
            )
            for i in range(6000)
        ]
        doc = SubtitleDocument(format=SubtitleFormat.ASS, entries=entries)
        captured = {}
        timeline = types.SimpleNamespace(
            set_subtitle_regions=lambda regs: captured.setdefault("regions", regs),
            set_entry_label_provider=lambda fn: captured.__setitem__("provider", fn),
        )
        player = types.SimpleNamespace(
            _disposed=False,
            _timeline=timeline,
            document=doc,
            _regions_from_document=VideoPlayerWidget._regions_from_document,
        )
        VideoPlayerWidget.refresh_timeline_regions(player)
        # Zero eager tag stripping across the 6000 cues!
        assert strip_calls == []
        assert len(captured["regions"]) == 6000
        # Calling the lazy provider resolves just the requested entry on demand.
        assert captured["provider"](42) == "Line 42"
        assert len(strip_calls) == 1

    def test_scrollbar_change_delegates_to_timeline_scroll_view_to(self):
        scrolled = []
        timeline = types.SimpleNamespace(
            scroll_view_to=lambda start: scrolled.append(start)
        )
        player = types.SimpleNamespace(_syncing_scrollbar=False, _timeline=timeline)
        adj = types.SimpleNamespace(get_value=lambda: 125.0)
        VideoPlayerWidget._on_timeline_scrollbar_changed(player, adj)
        assert scrolled == [125.0]


class TestSubtitleScaleKeyHandling:
    """Modifier-safe subtitle size shortcuts (+, =, -, 0, keypad) & MenuButton focus."""

    def _make_stub_player(self, initial=1.0):
        state = {"val": initial}
        slider = types.SimpleNamespace(
            get_value=lambda: state["val"],
            set_value=lambda v: state.__setitem__("val", v),
        )
        player = types.SimpleNamespace(subtitle_scale_slider=slider)
        return player, state

    @pytest.mark.unit
    def test_plain_and_shift_plus_and_keypad_adjust_scale(self):
        from gi.repository import Gdk

        player, state = self._make_stub_player(1.0)
        shift = int(Gdk.ModifierType.SHIFT_MASK)

        # Plain and shifted main-row keys work across international layouts
        # (e.g. US Shift+'+', QWERTZ Shift+0 -> KEY_equal, AZERTY Shift+à -> KEY_0).
        assert VideoPlayerWidget.handle_subtitle_scale_key(player, Gdk.KEY_plus, 0) is True
        assert state["val"] == pytest.approx(1.05)
        assert VideoPlayerWidget.handle_subtitle_scale_key(player, Gdk.KEY_plus, shift) is True
        assert state["val"] == pytest.approx(1.10)
        assert VideoPlayerWidget.handle_subtitle_scale_key(player, Gdk.KEY_equal, 0) is True
        assert state["val"] == pytest.approx(1.15)
        assert VideoPlayerWidget.handle_subtitle_scale_key(player, Gdk.KEY_equal, shift) is True
        assert state["val"] == pytest.approx(1.20)
        assert VideoPlayerWidget.handle_subtitle_scale_key(player, Gdk.KEY_KP_Add, 0) is True
        assert state["val"] == pytest.approx(1.25)

        # Minus (plain/shifted) and keypad subtract decrease scale.
        assert VideoPlayerWidget.handle_subtitle_scale_key(player, Gdk.KEY_minus, 0) is True
        assert state["val"] == pytest.approx(1.20)
        assert VideoPlayerWidget.handle_subtitle_scale_key(player, Gdk.KEY_minus, shift) is True
        assert state["val"] == pytest.approx(1.15)
        assert VideoPlayerWidget.handle_subtitle_scale_key(player, Gdk.KEY_KP_Subtract, 0) is True
        assert state["val"] == pytest.approx(1.10)

        # 0 (plain/shifted) and keypad 0 reset to 1.0.
        assert VideoPlayerWidget.handle_subtitle_scale_key(player, Gdk.KEY_0, 0) is True
        assert state["val"] == pytest.approx(1.0)
        state["val"] = 1.25
        assert VideoPlayerWidget.handle_subtitle_scale_key(player, Gdk.KEY_0, shift) is True
        assert state["val"] == pytest.approx(1.0)
        state["val"] = 1.3
        assert VideoPlayerWidget.handle_subtitle_scale_key(player, Gdk.KEY_KP_0, 0) is True
        assert state["val"] == pytest.approx(1.0)

    @pytest.mark.unit
    def test_modifier_combos_are_rejected(self):
        from gi.repository import Gdk

        player, state = self._make_stub_player(1.0)
        ctrl = int(Gdk.ModifierType.CONTROL_MASK)
        alt = int(Gdk.ModifierType.ALT_MASK)
        super_mod = int(Gdk.ModifierType.SUPER_MASK)
        shift = int(Gdk.ModifierType.SHIFT_MASK)

        rejected = (
            (Gdk.KEY_plus, ctrl),
            (Gdk.KEY_plus, alt),
            (Gdk.KEY_plus, super_mod),
            (Gdk.KEY_plus, ctrl | shift),
            (Gdk.KEY_equal, ctrl),
            (Gdk.KEY_equal, alt),
            (Gdk.KEY_equal, super_mod),
            (Gdk.KEY_equal, ctrl | shift),
            (Gdk.KEY_minus, ctrl),
            (Gdk.KEY_minus, alt),
            (Gdk.KEY_minus, super_mod),
            (Gdk.KEY_minus, ctrl | shift),
            (Gdk.KEY_0, ctrl),
            (Gdk.KEY_0, alt),
            (Gdk.KEY_0, super_mod),
            (Gdk.KEY_0, ctrl | shift),
            # US Shift+0 produces KEY_parenright and must not reset scale.
            (Gdk.KEY_parenright, shift),
            # Keypad keys stay plain-only.
            (Gdk.KEY_KP_0, shift),
            (Gdk.KEY_KP_0, ctrl),
            (Gdk.KEY_KP_Add, shift),
            (Gdk.KEY_KP_Add, ctrl),
            (Gdk.KEY_KP_Subtract, shift),
            (Gdk.KEY_KP_Subtract, alt),
        )
        for keyval, mods in rejected:
            assert VideoPlayerWidget.handle_subtitle_scale_key(player, keyval, mods) is False
        assert state["val"] == pytest.approx(1.0)

    @pytest.mark.unit
    def test_missing_slider_is_safe_noop(self):
        from gi.repository import Gdk

        player = types.SimpleNamespace()
        assert VideoPlayerWidget.handle_subtitle_scale_key(player, Gdk.KEY_plus, 0) is False

    @pytest.mark.unit
    def test_disable_menu_button_focus_on_click(self):
        from gi.repository import Gdk, Gtk

        if Gdk.Display.get_default() is None:
            pytest.skip("no display available")
        mb = Gtk.MenuButton()
        VideoPlayerWidget._disable_menu_button_focus_on_click(mb)
        assert mb.get_focus_on_click() is False
        assert mb.get_first_child().get_focus_on_click() is False
        assert mb.get_first_child().get_focusable() is True
