"""
Video player widget with subtitle overlay powered by libmpv.

Video is decoded and rendered by mpv (libmpv). Subtitles are rendered by
libass *inside* mpv itself, which gives frame-accurate timing and faithful
ASS/SSA styling that matches real-world players.

The editor document is serialized to a temporary subtitle file and fed to mpv
(added as an external track, reloaded on edit). This removes the custom cue
binary-search and the 250ms polling timer that previously caused some lines to
be missed, while keeping the preview in sync with editor changes via a short
debounce.
"""

import gi
import locale
import math
import os
import tempfile
import threading
from typing import Optional

from gsub.logger import get_logger
from gsub.utils import read_preferences, write_preferences

logger = get_logger(__name__)

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

import ctypes

from gi.repository import Adw, Gdk, GLib, GObject, Gtk

# PyOpenGL provides a portable way to bridge mpv's render context with the
# Gtk.GLArea's GL context: it resolves GL functions through GLX on X11 and
# EGL on Wayland.
from mpv import MPV, MpvRenderContext, MpvGlGetProcAddressFn

# libmpv stomps on the numeric locale, which breaks number parsing elsewhere.
locale.setlocale(locale.LC_NUMERIC, "C")

from gsub.audio_peaks import WaveformLoader
from gsub.extractors import (
    extract_track,
    list_audio_streams,
    list_subtitle_tracks,
)
from gsub.extractors.mkv_fonts import cleanup_font_dir, extract_mkv_fonts
from gsub.models import SubtitleDocument, SubtitleFormat
from gsub.parsers.ass_parser import ASSParser
from gsub.parsers.srt_parser import SRTParser
from gsub.parsers.vtt_parser import VTTParser
from gsub.quality import visible_text as _visible_text
from gsub.resources import get_translator, template_resource_path
from gsub.timing import PlaybackSettings, cue_playback_bounds
from gsub.widgets.timeline import TimelineWidget

_ = get_translator()

_DEBOUNCE_MS = 120
_HEAVY_DEBOUNCE_MS = 400
_HEAVY_ENTRY_THRESHOLD = 5000
_WAVEFORM_POLL_MS = 100
_SEEK_POLL_MS = 20
_SEEK_TIMEOUT_US = 2_000_000
_VOLUME_SAVE_DEBOUNCE_MS = 250


# Map mpv-reported subtitle codec names to our internal family. mpv uses the
# same codec vocabulary as FFmpeg/PyAV for the common text subtitle codecs.
_MPV_CODEC_FAMILIES = {
    "ass": "ass",
    "ssa": "ssa",
    "subrip": "srt",
    "srt": "srt",
    "text": "srt",
    "mov_text": "srt",
    "webvtt": "vtt",
    "vtt": "vtt",
}


def _extract_end_file_error(event) -> Optional[str]:
    """Return a human-readable error message if an mpv end-file event failed."""
    if event is None:
        return None
    if isinstance(event, dict):
        if event.get("reason") in ("error", 4):
            err = event.get("file_error") or event.get("error")
            return str(err) if err else _("Failed to load or decode media")
        return None
    data = getattr(event, "data", None)
    if data is not None and getattr(data, "reason", None) in ("error", 4):
        err = getattr(data, "error", None)
        if isinstance(err, int) and err != 0:
            return _("Media playback error (mpv error %d)") % err
        return str(err) if err else _("Failed to load or decode media")
    try:
        d = event.as_dict()
        if isinstance(d, dict) and d.get("reason") in ("error", 4):
            err = d.get("file_error") or d.get("error")
            return (
                _("Media playback error: %s") % err
                if err
                else _("Failed to load or decode media")
            )
    except Exception:
        pass
    return None


def _mpv_codec_family(codec: Optional[str]) -> Optional[str]:
    return _MPV_CODEC_FAMILIES.get((codec or "").lower())


def _family_matches(a: Optional[str], b: Optional[str]) -> bool:
    """True when two codec families are compatible for matching.

    ``ass`` and ``ssa`` are interchangeable (same container representation).
    """
    if a is None or b is None:
        return False
    if a == b:
        return True
    return a in ("ass", "ssa") and b in ("ass", "ssa")


def _detect_egl():
    """Return True when running on a Wayland display (EGL backend)."""
    try:
        display = Gdk.Display.get_default()
        return display is not None and "wayland" in (display.get_name() or "").lower()
    except Exception:
        return False


def _make_get_proc_address():
    """Build an mpv-compatible OpenGL get-proc-address callback.

    Resolves GL functions through GLX on X11 and EGL on Wayland. Also returns
    a helper that reads the currently bound draw framebuffer (used by mpv's
    render call), via the matching native GL library.
    """
    use_egl = _detect_egl()
    provider = None
    gl_lib = None

    if not use_egl:
        try:
            from OpenGL import GLX

            def _glx_get(name):
                return GLX.glXGetProcAddress(name.decode("utf-8"))

            provider = _glx_get
            try:
                gl_lib = ctypes.CDLL("libGL.so.1")
            except OSError:
                gl_lib = None
        except (AttributeError, ImportError):
            provider = None

    if provider is None:
        try:
            from OpenGL import EGL

            def _egl_get(name):
                return EGL.eglGetProcAddress(name.decode("utf-8"))

            provider = _egl_get
        except (AttributeError, ImportError):
            provider = None
        # glGetIntegerv for GLES lives in libGLESv2.
        for soname in ("libGLESv2.so.2", "libGLESv2.so.1", "libGLESv2.so"):
            try:
                gl_lib = ctypes.CDLL(soname)
                break
            except OSError:
                continue

    if provider is None:
        raise RuntimeError("Cannot initialize OpenGL: no GLX or EGL available")

    def wrapper(_ctx, name):
        address = provider(name)
        return ctypes.cast(address, ctypes.c_void_p).value

    def get_draw_fbo():
        if gl_lib is None:
            return 0
        try:
            gl_lib.glGetIntegerv.restype = None
            gl_lib.glGetIntegerv.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_int)]
            out = ctypes.c_int(0)
            gl_lib.glGetIntegerv(0x8CA6, ctypes.byref(out))  # GL_DRAW_FRAMEBUFFER_BINDING
            return out.value
        except Exception:
            return 0

    return MpvGlGetProcAddressFn(wrapper), get_draw_fbo


# Player preferences live in ~/.config/gsub/preferences.conf (see
# gsub.utils.read_preferences/write_preferences).


@Gtk.Template(resource_path=template_resource_path("video-player"))
class VideoPlayerWidget(Gtk.Box):
    """Video player widget that renders subtitles through libmpv."""

    __gtype_name__ = "GsubVideoPlayer"

    __gsignals__ = {
        "position-changed": (GObject.SignalFlags.RUN_FIRST, None, (float,)),
        "duration-changed": (GObject.SignalFlags.RUN_FIRST, None, (float,)),
        "state-changed": (GObject.SignalFlags.RUN_FIRST, None, (bool,)),  # True=playing
        # Emitted once per loaded video, as soon as mpv's track-list has been
        # parsed into a non-empty audio/subtitle list (replaces timeout hacks).
        "tracks-ready": (GObject.SignalFlags.RUN_FIRST, None, ()),
        # Forwarded from the timeline: a region was Ctrl+dragged
        # (entry position + committed whole-ms bounds) or Ctrl+clicked
        # (entry position to select in the subtitle list).
        "region-adjusted": (GObject.SignalFlags.RUN_FIRST, None, (int, int, int)),
        "regions-adjusted": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "region-selected": (GObject.SignalFlags.RUN_FIRST, None, (int,)),
        "region-created": (GObject.SignalFlags.RUN_FIRST, None, (int, int)),
        # Emitted when mpv fails to load or decode media.
        "media-error": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
    }

    # Template children.
    media_error_banner = Gtk.Template.Child()
    video_frame = Gtk.Template.Child()
    video_area = Gtk.Template.Child()
    controls_box = Gtk.Template.Child()
    seek_bar = Gtk.Template.Child()
    play_button = Gtk.Template.Child()
    frame_back_button = Gtk.Template.Child()
    frame_forward_button = Gtk.Template.Child()
    time_button = Gtk.Template.Child()
    time_label = Gtk.Template.Child()
    timeline_slot = Gtk.Template.Child()
    timeline_scrollbar = Gtk.Template.Child()
    duration_label = Gtk.Template.Child()
    options_button = Gtk.Template.Child()
    options_box = Gtk.Template.Child()
    tracks_button = Gtk.Template.Child()
    volume_scale = Gtk.Template.Child()
    waveform_toggle = Gtk.Template.Child()
    zoom_out_button = Gtk.Template.Child()
    zoom_reset_button = Gtk.Template.Child()
    zoom_in_button = Gtk.Template.Child()
    cue_controls_button = Gtk.Template.Child()
    speed_pill_button = Gtk.Template.Child()
    sub_visibility_button = Gtk.Template.Child()
    mute_button = Gtk.Template.Child()
    video_info_label = Gtk.Template.Child()

    def __init__(self):
        super().__init__()

        self.document: Optional[SubtitleDocument] = None
        self._video_path: Optional[str] = None
        self._is_seeking = False
        self._timeline_scrubbing = False
        self._seek_generation = 0
        self._media_generation = 0
        self._seek_poll_id = None
        self._pending_seek = None
        self._position_event_serial = 0
        self._position_event_floor = 0
        self._last_applied_position_serial = 0
        self._frame_event_serial = 0
        self._frame_event_floor = 0
        self._displayed_position = 0.0
        self._duration = 0.0
        self._selected_position = -1
        self._cue_playback = None
        self._cue_poll_id = None
        self._cue_reset_failed = False
        self._playback_settings = self._load_playback_settings()

        # Track management
        self._audio_tracks = []
        self._subtitle_tracks = []
        self._current_audio_track = -1
        self._current_subtitle_track = -1
        self._audio_muted_explicitly = False
        self._tracks_detected = False
        self._tracks_ready_emitted = False
        self._mpv_track_list = []
        # Extracted MKV font directory (passed to libass via sub_fonts_dir).
        self._font_dir: Optional[str] = None
        # Video stream metadata for readout.
        self._video_fps = 0.0
        self._video_width = 0
        self._video_height = 0
        self._video_frame_num = 0
        self._syncing_scrollbar = False
        self._syncing_volume = False
        self._syncing_sub_visibility = False
        self._volume_save_source = None
        self._volume = 1.0
        self._muted = False
        # Maps the position in ``_subtitle_tracks`` (mpv's subtitle list) to the
        # matching PyAV ``SubtitleTrack`` so extraction uses the correct
        # container stream index (mpv's own track id is NOT the stream index).
        self._pyav_track_map = {}
        # Maps an mpv audio track id to the PyAV container stream index of the
        # same stream, so the waveform decodes the audio actually played.
        self._pyav_audio_map = {}
        # Path the mapping was built for, so we only probe the file once, and
        # whether that background probe finished for the current video.
        self._pyav_video_path = None
        self._pyav_probe_done = False
        # Generation token: bumped on every (re)schedule so a stale background
        # build (e.g. one kicked off with an empty track list) cannot overwrite
        # a newer, correct mapping.
        self._pyav_mapping_gen = 0

        # Editor subtitle feeding
        self._temp_sub_path: Optional[str] = None
        self._editor_sub_id = None
        self._redraw_source = None

        # mpv state
        self._mpv = None
        self._render_ctx = None
        self._get_draw_fbo = None
        self._disposed = False
        # Video load deferred until the GLArea is realized (see load_video).
        self._pending_load_path = None

        # Waveform state (background peak extraction, polled from the UI).
        self._waveform_loader: Optional[WaveformLoader] = None
        self._waveform_poll_id = None
        self._waveform_cache_max_bytes: Optional[int] = None
        self._waveform_toggle_wired = False
        self._syncing_subtitle_scale = False
        # Created in _wire_controls (None when mpv failed to initialise).
        self._timeline: Optional[TimelineWidget] = None

        try:
            self._mpv = MPV(
                vo="libmpv",
                log_handler=self._mpv_log,
                loglevel="warn",
                keep_open="yes",
                osd_level="0",
                hr_seek="yes",
                video_timing_offset="0",
                sub_visibility="yes",
            )
        except Exception as exc:  # pragma: no cover - depends on libmpv presence
            logger.error(f"Failed to initialise mpv: {exc}")
            self._show_error_state()
            return

        self._mpv.observe_property("time-pos", self._on_mpv_time_pos)
        self._mpv.observe_property("duration", self._on_mpv_duration)
        self._mpv.observe_property("pause", self._on_mpv_pause)
        self._mpv.observe_property("eof-reached", self._on_mpv_eof)
        self._mpv.observe_property("track-list", self._on_mpv_track_list)
        self._mpv.observe_property("sid", self._on_mpv_sid)
        self._mpv.observe_property("seeking", self._on_mpv_seeking)
        self._mpv.observe_property("container-fps", self._on_mpv_video_info)
        self._mpv.observe_property("estimated-vf-fps", self._on_mpv_video_info)
        self._mpv.observe_property("width", self._on_mpv_video_info)
        self._mpv.observe_property("height", self._on_mpv_video_info)
        self._mpv.observe_property("estimated-frame-number", self._on_mpv_video_info)

        try:
            @self._mpv.event_callback("end-file")
            def _on_end_file(event):
                if getattr(self, "_disposed", False):
                    return
                msg = _extract_end_file_error(event)
                if msg:
                    media_gen = getattr(self, "_media_generation", 0)
                    GLib.idle_add(self._report_media_error, msg, media_gen)
        except Exception as exc:  # pragma: no cover - depends on python-mpv build
            logger.debug(f"Could not attach mpv end-file callback: {exc}")

        self.video_area.set_auto_render(False)
        self.video_area.connect("realize", self._on_glarea_realize)
        self.video_area.connect("unrealize", self._on_glarea_unrealize)
        self.video_area.connect("render", self._on_glarea_render)
        self.connect("unrealize", self._on_widget_unrealize)

        # Click-to-play/pause on the video display area.
        video_click = Gtk.GestureClick.new()
        video_click.set_button(1)
        video_click.connect("released", self._on_video_area_clicked)
        self.video_area.add_controller(video_click)

        self._wire_controls()
        self._setup_key_controller()

    # ------------------------------------------------------------------ #
    # mpv logging
    # ------------------------------------------------------------------ #
    def _mpv_log(self, level, prefix, text):
        logger.debug(f"[mpv:{level}] {prefix}: {text}")

    # ------------------------------------------------------------------ #
    # Gtk.GLArea <-> mpv render context embedding
    # ------------------------------------------------------------------ #
    def _on_glarea_realize(self, area):
        area.make_current()
        if self._mpv is None:
            return
        try:
            callback, self._get_draw_fbo = _make_get_proc_address()
            self._render_ctx = MpvRenderContext(
                self._mpv,
                "opengl",
                opengl_init_params={"get_proc_address": callback},
            )
            self._render_ctx.update_cb = self._on_mpv_update
        except Exception as exc:  # pragma: no cover - depends on GL stack
            logger.error(f"Failed to create mpv render context: {exc}")
            self._render_ctx = None
        else:
            # The GLArea realizes only when the editor page is mapped; replay
            # a load deferred from a cold start now that rendering is possible.
            pending = self._pending_load_path
            self._pending_load_path = None
            if pending is not None:
                self.load_video(pending)
        area.queue_render()

    def _on_mpv_update(self):
        if self._render_ctx is not None and not self._disposed:
            GLib.idle_add(self._schedule_render)

    def _schedule_render(self):
        if self._disposed or self._render_ctx is None:
            return
        self.video_area.queue_render()

    def _on_glarea_render(self, area, context):
        if self._render_ctx is None:
            return False
        factor = area.get_scale_factor()
        width = int(area.get_width() * factor)
        height = int(area.get_height() * factor)
        fbo = self._get_draw_fbo()
        try:
            self._render_ctx.render(
                flip_y=True,
                opengl_fbo={"w": width, "h": height, "fbo": fbo},
                block_for_target_time=False,
            )
        except Exception as exc:  # pragma: no cover
            logger.debug(f"mpv render error: {exc}")
        return True

    def _on_glarea_unrealize(self, area):
        if self._render_ctx is not None:
            try:
                self._render_ctx.free()
            except Exception:  # pragma: no cover
                pass
            self._render_ctx = None

    # ------------------------------------------------------------------ #
    # Public API (kept compatible with window.py)
    # ------------------------------------------------------------------ #
    def set_document(self, document: Optional[SubtitleDocument]):
        """Set the subtitle document to preview."""
        if getattr(self, "_cue_playback", None) is not None:
            self.clear_cue_playback(pause=True)
        self._selected_position = -1
        self.document = document
        timeline = getattr(self, "_timeline", None)
        if timeline is not None:
            if hasattr(timeline, "set_time_step_ms"):
                step_ms = (
                    10
                    if document is not None
                    and document.format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
                    else 1
                )
                timeline.set_time_step_ms(step_ms)
            if hasattr(timeline, "set_selected_positions"):
                timeline.set_selected_positions([])
        # Drop any previously-added editor track (and its temp file) so a fresh
        # one is created on the next sync. This also clears the preview when an
        # empty document is set (e.g. "New File").
        self._remove_editor_sub(remove_temp=True)
        self._sync_editor_sub()
        self.refresh_timeline_regions()
        if self._mpv is not None:
            GLib.idle_add(self.video_area.queue_render)

    def _clear_media_error(self):
        banner = getattr(self, "media_error_banner", None)
        if banner is not None:
            banner.set_revealed(False)

    def _report_media_error(self, message: str, media_generation=None):
        if getattr(self, "_disposed", False):
            return False
        if (
            media_generation is not None
            and media_generation != getattr(self, "_media_generation", 0)
        ):
            return False
        banner = getattr(self, "media_error_banner", None)
        if banner is not None:
            banner.set_title(message)
            banner.set_revealed(True)
        emit = getattr(self, "emit", None)
        if emit is not None:
            emit("media-error", message)
        return False

    def _cleanup_fonts(self):
        font_dir = getattr(self, "_font_dir", None)
        if font_dir:
            cleanup_font_dir(font_dir)
            self._font_dir = None
        if self._mpv is not None:
            try:
                self._mpv.sub_fonts_dir = ""
            except Exception:
                pass

    def _start_font_extraction(self, file_path: str, media_gen: int):
        if not file_path:
            return

        def worker():
            font_dir, extracted = extract_mkv_fonts(file_path)
            if not font_dir:
                return
            if (
                getattr(self, "_disposed", False)
                or getattr(self, "_media_generation", 0) != media_gen
                or getattr(self, "_video_path", None) != file_path
            ):
                cleanup_font_dir(font_dir)
                return

            def apply_fonts():
                if (
                    getattr(self, "_disposed", False)
                    or getattr(self, "_media_generation", 0) != media_gen
                    or getattr(self, "_video_path", None) != file_path
                ):
                    cleanup_font_dir(font_dir)
                    return False
                prev_dir = getattr(self, "_font_dir", None)
                if prev_dir and prev_dir != font_dir:
                    cleanup_font_dir(prev_dir)
                self._font_dir = font_dir
                if self._mpv is not None:
                    try:
                        self._mpv.sub_fonts_dir = font_dir
                    except Exception as exc:
                        logger.debug(f"Could not set sub_fonts_dir: {exc}")
                    if extracted:
                        self._sync_editor_sub()
                return False

            GLib.idle_add(apply_fonts)

        threading.Thread(target=worker, daemon=True).start()

    def load_video(self, file_path: str):
        """Load a video file into mpv.

        When the GLArea has not been realized yet (the editor page was never
        mapped, e.g. a cold "Open With" start), the load is deferred: with
        ``vo=libmpv`` a loadfile issued before a render context exists
        initializes mpv without usable video output (audio-only).
        ``_on_glarea_realize`` replays the pending path once the render
        context is up.
        """
        if self._mpv is None:
            return

        VideoPlayerWidget._clear_media_error(self)
        VideoPlayerWidget._cleanup_fonts(self)
        VideoPlayerWidget._cancel_pending_seek(self)
        self._media_generation = getattr(self, "_media_generation", 0) + 1
        media_gen = self._media_generation
        navigation = getattr(self, "timestamp_popover", None)
        if navigation is not None:
            navigation.popdown()
            self.time_button.set_sensitive(False)
        if getattr(self, "_cue_playback", None) is not None:
            self.clear_cue_playback(pause=True)
        self._duration = 0.0
        self._video_fps = 0.0
        self._video_width = 0
        self._video_height = 0
        self._video_frame_num = 0
        self._displayed_position = 0.0
        self._last_applied_position_serial = getattr(self, "_position_event_serial", 0)
        VideoPlayerWidget._update_video_info_label(self)
        self._seek_hold_end = False
        timeline = getattr(self, "_timeline", None)
        if timeline is not None:
            timeline.set_duration(0.0)
        self._timeline_scrubbing = False
        self._is_seeking = False
        VideoPlayerWidget._publish_position(self, 0.0)
        self._video_path = file_path
        self._editor_sub_id = None
        self._audio_tracks = []
        self._subtitle_tracks = []
        self._mpv_track_list = []
        self._tracks_detected = False
        self._tracks_ready_emitted = False
        # The stream mappings of the previous video are invalid now; they are
        # rebuilt (and the waveform restarted) once tracks are detected.
        self._pyav_track_map = {}
        self._pyav_audio_map = {}
        self._pyav_probe_done = False
        # Reset the user's track selection so a fresh video starts clean
        # (editor document selected by default, no stale embedded track).
        self._current_audio_track = -1
        self._current_subtitle_track = -1
        self._audio_muted_explicitly = False

        if not self.video_area.get_realized():
            self._pending_load_path = file_path
            return
        self._pending_load_path = None

        # Any waveform from the previous video is invalid now; restart the
        # extraction for the new file when the strip is enabled.
        self._stop_waveform_load()

        try:
            self._mpv.loadfile(file_path)
            self._mpv.pause = True
        except Exception as exc:
            logger.error(f"mpv loadfile failed: {exc}")
            VideoPlayerWidget._report_media_error(
                self, _("Could not load video: %s") % exc, media_gen
            )
            return

        VideoPlayerWidget._start_font_extraction(self, file_path, media_gen)

        try:
            # The preview is editor-centric: do not auto-show an embedded
            # subtitle track (mpv defaults to "auto"). With no editor document
            # loaded this keeps the preview subtitle-free; once a document is
            # set, its external track is selected instead.
            if not (self.document and self.document.entries):
                self._mpv.sid = False
        except Exception:
            pass

        # Feed the editor document (if any) as an external subtitle track.
        self._sync_editor_sub()
        self._start_waveform_load()
        GLib.idle_add(self.video_area.queue_render)

    def play(self):
        """Start playback."""
        if self._mpv is not None:
            if (getattr(self, "_cue_reset_failed", False)
                    and not self.clear_cue_playback(pause=True)):
                return
            self._mpv.pause = False

    def pause(self):
        """Pause playback."""
        if self._mpv is not None:
            self._mpv.pause = True

    def toggle_play_pause(self):
        """Toggle between play and pause."""
        if self._mpv is not None:
            if (getattr(self, "_cue_reset_failed", False)
                    and not self.clear_cue_playback(pause=True)):
                return
            self._mpv.pause = not self._mpv.pause

    def seek(self, position_sec: float):
        """Queue an exact seek and reconcile its marker to the decoded frame.

        Return whether mpv accepted the request. The requested position is
        shown immediately; the completion poll replaces it with mpv's actual
        position, including when playback is paused.
        """
        if (self._mpv is None or getattr(self, "_disposed", False)
                or not getattr(self, "_video_path", None)
                or getattr(self, "_pending_load_path", None) is not None):
            return False
        try:
            target = float(position_sec)
        except (TypeError, ValueError):
            return False
        if isinstance(position_sec, bool) or not math.isfinite(target):
            return False
        target = max(0.0, target)
        duration = getattr(self, "_duration", 0.0)
        if duration > 0:
            target = min(target, duration)
        if getattr(self, "_cue_playback", None) is not None:
            self.clear_cue_playback()
        previous = VideoPlayerWidget._read_actual_position(self)
        if previous is None:
            previous = getattr(self, "_last_actual_position", 0.0)
        VideoPlayerWidget._cancel_pending_seek(self)
        self._seek_hold_end = duration > 0 and target >= duration
        generation = self._seek_generation
        self._pending_seek = {"target": target, "previous": previous,
                              "started_at": GLib.get_monotonic_time(),
                              "saw_seeking": False}
        self._is_seeking = True
        try:
            self._mpv.seek(target, reference="absolute", precision="exact")
        except Exception as exc:
            logger.error(f"mpv seek failed: {exc}")
            VideoPlayerWidget._finish_seek(self, generation, previous)
            return False
        timeline = getattr(self, "_timeline", None)
        if timeline is not None and hasattr(timeline, "resume_auto_follow"):
            timeline.resume_auto_follow()
        VideoPlayerWidget._publish_position(self, target)
        self._seek_poll_id = GLib.timeout_add(
            _SEEK_POLL_MS, VideoPlayerWidget._poll_seek_completion, self, generation)
        area = getattr(self, "video_area", None)
        if area is not None:
            GLib.idle_add(area.queue_render)
        return True

    def _cancel_pending_seek(self):
        """Invalidate queued callbacks and keep at most one completion poll."""
        self._seek_generation = getattr(self, "_seek_generation", 0) + 1
        source = getattr(self, "_seek_poll_id", None)
        self._seek_poll_id = None
        if source is not None:
            GLib.source_remove(source)
        self._pending_seek = None
        self._is_seeking = bool(getattr(self, "_timeline_scrubbing", False))
        self._position_event_floor = getattr(self, "_position_event_serial", 0)
        self._frame_event_floor = getattr(self, "_frame_event_serial", 0)

    def _read_actual_position(self):
        try:
            value = self._mpv.time_pos
            value = float(value) if value is not None else None
            return value if value is not None and math.isfinite(value) else None
        except Exception:
            return None

    def _read_actual_frame(self, actual_pos=None):
        """Read mpv's decoded frame number, rejecting transient 0/None values."""
        mpv = getattr(self, "_mpv", None)
        if mpv is None:
            return None
        try:
            raw = getattr(mpv, "estimated_frame_number", None)
            if raw is None or isinstance(raw, bool):
                return None
            val = int(raw)
        except Exception:
            return None
        if val < 0:
            return None
        fps = getattr(self, "_video_fps", 0.0) or 0.0
        if fps > 0 and actual_pos is not None:
            expected = max(0, int(round(actual_pos * fps)))
            if (val == 0 and expected > 0) or abs(val - expected) > 2:
                return None
        return val

    def _publish_position(self, position, frame_num=None):
        if position is None or getattr(self, "_disposed", False):
            return
        self._displayed_position = position
        fps = getattr(self, "_video_fps", 0.0) or 0.0
        if frame_num is not None:
            self._video_frame_num = max(0, int(frame_num))
        elif fps > 0:
            self._video_frame_num = max(0, int(round(position * fps)))
        label = getattr(self, "time_label", None)
        if label is not None:
            label.set_text(VideoPlayerWidget._format_time(position))
        timeline = getattr(self, "_timeline", None)
        if timeline is not None and not getattr(self, "_timeline_scrubbing", False):
            timeline.set_position(position)
        VideoPlayerWidget._update_video_info_label(self, position)
        emit = getattr(self, "emit", None)
        if emit is not None:
            emit("position-changed", position)

    def _on_mpv_video_info(self, name, value):
        if getattr(self, "_disposed", False) or value is None:
            return
        media_gen = getattr(self, "_media_generation", 0)
        if name == "estimated-frame-number":
            self._frame_event_serial = getattr(self, "_frame_event_serial", 0) + 1
            GLib.idle_add(
                self._apply_mpv_video_info,
                name,
                value,
                media_gen,
                getattr(self, "_seek_generation", 0),
                self._frame_event_serial,
                getattr(self, "_position_event_serial", 0),
                priority=GLib.PRIORITY_DEFAULT,
            )
            return
        GLib.idle_add(
            self._apply_mpv_video_info,
            name,
            value,
            media_gen,
            priority=GLib.PRIORITY_DEFAULT,
        )

    def _apply_mpv_video_info(
        self,
        name,
        value,
        media_generation=None,
        seek_generation=None,
        frame_serial=None,
        pos_serial=None,
    ):
        if (
            getattr(self, "_disposed", False)
            or value is None
            or (
                media_generation is not None
                and media_generation != getattr(self, "_media_generation", 0)
            )
        ):
            return
        if name in ("container-fps", "estimated-vf-fps"):
            try:
                fps = float(value)
                if math.isfinite(fps) and fps > 0:
                    self._video_fps = fps
                    displayed = getattr(self, "_displayed_position", 0.0) or 0.0
                    if getattr(self, "_video_frame_num", 0) <= 0 and displayed > 0:
                        self._video_frame_num = max(0, int(round(displayed * fps)))
            except (TypeError, ValueError):
                pass
        elif name == "width":
            try:
                self._video_width = max(0, int(value))
            except (TypeError, ValueError):
                pass
        elif name == "height":
            try:
                self._video_height = max(0, int(value))
            except (TypeError, ValueError):
                pass
        elif name == "estimated-frame-number":
            if (
                (
                    seek_generation is not None
                    and seek_generation != getattr(self, "_seek_generation", 0)
                )
                or (
                    frame_serial is not None
                    and frame_serial <= getattr(self, "_frame_event_floor", 0)
                )
                or (
                    pos_serial is not None
                    and pos_serial < getattr(self, "_last_applied_position_serial", 0)
                )
                or getattr(self, "_pending_seek", None) is not None
                or getattr(self, "_is_seeking", False)
                or getattr(self, "_timeline_scrubbing", False)
            ):
                return
            cue = getattr(self, "_cue_playback", None)
            if cue is not None and not cue.get("armed", True):
                return
            mpv = getattr(self, "_mpv", None)
            if mpv is not None:
                try:
                    if bool(getattr(mpv, "seeking", False)):
                        return
                except Exception:
                    pass
            try:
                if isinstance(value, bool):
                    return
                frame_val = max(0, int(value))
            except (TypeError, ValueError):
                return
            fps = getattr(self, "_video_fps", 0.0) or 0.0
            displayed = getattr(self, "_displayed_position", 0.0) or 0.0
            if fps > 0:
                expected = max(0, int(round(displayed * fps)))
                if (frame_val == 0 and expected > 0) or abs(frame_val - expected) > 2:
                    return
            self._video_frame_num = frame_val
        VideoPlayerWidget._update_video_info_label(self)

    def _update_video_info_label(self, pos=None):
        label = getattr(self, "video_info_label", None)
        if label is None:
            return
        if not getattr(self, "_video_path", None):
            label.set_visible(False)
            return
        fps = getattr(self, "_video_fps", 0.0) or 0.0
        w = getattr(self, "_video_width", 0) or 0
        h = getattr(self, "_video_height", 0) or 0
        if fps <= 0 and (w <= 0 or h <= 0):
            label.set_visible(False)
            return
        if pos is None:
            pos = getattr(self, "_displayed_position", None)
        parts = []
        if fps > 0:
            fps_str = f"{fps:.3f}".rstrip("0").rstrip(".")
            parts.append(_("%s fps") % fps_str)
        if w > 0 and h > 0:
            parts.append(f"{w}×{h}")
        if fps > 0:
            frame_num = getattr(self, "_video_frame_num", 0) or 0
            if (
                getattr(self, "_pending_seek", None) is not None
                or getattr(self, "_is_seeking", False)
                or getattr(self, "_timeline_scrubbing", False)
            ):
                if pos is not None:
                    frame_num = max(0, int(round(pos * fps)))
            elif frame_num <= 0 and pos is not None and pos > 0:
                frame_num = max(0, int(round(pos * fps)))
            parts.append(_("Frame %d") % frame_num)
        label.set_text(" • ".join(parts))
        label.set_visible(True)

    def _finish_seek(
        self,
        generation,
        actual,
        event_floor=None,
        frame_floor=None,
        actual_frame=None,
    ):
        if generation != getattr(self, "_seek_generation", 0):
            return
        source = getattr(self, "_seek_poll_id", None)
        self._seek_poll_id = None
        if source is not None:
            GLib.source_remove(source)
        self._pending_seek = None
        self._is_seeking = bool(getattr(self, "_timeline_scrubbing", False))
        # Events already queued by mpv before we sampled ``actual`` may predate
        # the decoded frame; they must not rewind a just-completed seek, while
        # newer events emitted after sampling remain eligible.
        self._position_event_floor = (
            getattr(self, "_position_event_serial", 0)
            if event_floor is None
            else event_floor
        )
        self._frame_event_floor = (
            getattr(self, "_frame_event_serial", 0)
            if frame_floor is None
            else frame_floor
        )
        if actual is not None:
            self._last_actual_position = actual
        VideoPlayerWidget._publish_position(self, actual, frame_num=actual_frame)

    def _poll_seek_completion(self, generation):
        if (getattr(self, "_disposed", False)
                or generation != getattr(self, "_seek_generation", 0)):
            return False
        request = getattr(self, "_pending_seek", None)
        if request is None:
            return False
        elapsed = GLib.get_monotonic_time() - request["started_at"]
        try:
            seeking = bool(self._mpv.seeking)
        except Exception:
            seeking = False
        request["saw_seeking"] |= seeking
        # Capture event floors BEFORE reading time_pos so any decoded-frame
        # observer emitted after this sample is never discarded on completion.
        event_floor = getattr(self, "_position_event_serial", 0)
        frame_floor = getattr(self, "_frame_event_serial", 0)
        actual = VideoPlayerWidget._read_actual_position(self)
        if not seeking:
            # Guard against sampling mpv's transient target time_pos right
            # before mpv flips seeking=True to begin decoding.
            try:
                seeking_after = bool(self._mpv.seeking)
            except Exception:
                seeking_after = False
            if seeking_after:
                seeking = True
                request["saw_seeking"] = True
        # Exact seeking resolves to an available decoded frame, whose PTS can
        # differ slightly from the requested millisecond timestamp.
        completed = (not seeking and actual is not None and
                     (request["saw_seeking"] or abs(actual - request["target"]) <= 0.1))
        if completed or elapsed >= _SEEK_TIMEOUT_US:
            resolved = actual if actual is not None else request["previous"]
            actual_frame = (
                VideoPlayerWidget._read_actual_frame(self, resolved)
                if actual is not None
                else None
            )
            VideoPlayerWidget._finish_seek(
                self,
                generation,
                resolved,
                event_floor=event_floor,
                frame_floor=frame_floor,
                actual_frame=actual_frame,
            )
            return False
        return True

    def skip(self, offset_ms: int):
        """Skip forward or backward by offset in milliseconds."""
        if self._mpv is None:
            return
        self.seek(max(0.0, self.get_position() + offset_ms / 1000.0))

    def frame_step(self, back: bool = False):
        """Advance one frame (or go back one frame with ``back=True``)."""
        if self._mpv is None:
            return
        VideoPlayerWidget._cancel_pending_seek(self)
        self._seek_hold_end = False
        if getattr(self, "_cue_playback", None) is not None:
            self.clear_cue_playback(pause=True)
        timeline = getattr(self, "_timeline", None)
        if timeline is not None and hasattr(timeline, "resume_auto_follow"):
            timeline.resume_auto_follow()
        try:
            self._mpv.command("frame-back-step" if back else "frame-step")
        except Exception as exc:
            logger.error(f"mpv frame step failed: {exc}")
        GLib.idle_add(self.video_area.queue_render)

    def get_position(self) -> float:
        """Current position, or the accepted target of a pending seek.

        Using the accepted target lets rapid relative nudges accumulate
        while mpv is still decoding the preceding request.
        """
        pending = getattr(self, "_pending_seek", None)
        if pending is not None:
            return pending["target"]
        if self._mpv is None:
            return 0.0
        try:
            value = self._mpv.time_pos
            return float(value) if value is not None else 0.0
        except Exception:
            return 0.0

    @property
    def cue_looping(self):
        return bool(self._cue_playback and self._cue_playback["loop"])

    def play_selected_cue(self, loop=False):
        """Play the selected cue with context; pause at its end or loop it.

        The seek is performed while paused. Playback starts only once mpv
        reports the target position, so stale pre-seek observer events cannot
        immediately stop a short cue or play audio from the old position.
        """
        if (self._mpv is None or self._disposed or not self._video_path
                or self._pending_load_path is not None or not self.document
                or not 0 <= self._selected_position < len(self.document.entries)):
            return False
        entry = self.document.entries[self._selected_position]
        try:
            bounds = self._cue_bounds(entry)
        except ValueError:
            self.clear_cue_playback(pause=True)
            return False
        if not self.clear_cue_playback(pause=True):
            return False
        VideoPlayerWidget._cancel_pending_seek(self)
        self._seek_hold_end = False
        try:
            self._mpv.pause = True
            self._mpv.speed = self._playback_settings.speed
            self._mpv.ab_loop_count = "inf"
            if loop:
                self._mpv.ab_loop_a, self._mpv.ab_loop_b = bounds
            self._cue_playback = {
                "entry": entry, "bounds": bounds, "loop": bool(loop),
                "armed": False, "requested_at": GLib.get_monotonic_time(),
            }
            timeline = getattr(self, "_timeline", None)
            if timeline is not None and hasattr(timeline, "resume_auto_follow"):
                timeline.resume_auto_follow()
            self._mpv.seek(bounds[0], reference="absolute", precision="exact")
            self._cue_poll_id = GLib.timeout_add(20, self._poll_cue_playback)
            self._update_cue_loop_ui()
            return True
        except Exception as error:
            logger.warning("Could not play selected subtitle: %s", error)
            self.clear_cue_playback(pause=True)
            return False

    def _cue_bounds(self, entry):
        settings = self._playback_settings
        return cue_playback_bounds(
            entry.start_time.total_milliseconds, entry.end_time.total_milliseconds,
            settings.pre_roll_ms, settings.post_roll_ms, self._duration)

    def clear_cue_playback(self, pause=False):
        """Leave cue preview mode, clearing native mpv loop properties.

        If a broken player rejects both loop resets, leave it paused and
        prevent ordinary Play from resuming an invisible native loop.
        """
        had_preview = getattr(self, "_cue_playback", None) is not None
        self._cue_playback = None
        if getattr(self, "_cue_poll_id", None) is not None:
            GLib.source_remove(self._cue_poll_id)
            self._cue_poll_id = None
        failures = 0
        if self._mpv is not None:
            for property_name in ("ab_loop_a", "ab_loop_b"):
                try:
                    setattr(self._mpv, property_name, "no")
                except Exception as error:
                    logger.debug("Could not clear %s: %s", property_name, error)
                    try:
                        self._mpv.command("set", property_name.replace("_", "-"), "no")
                    except Exception:
                        failures += 1
            self._cue_reset_failed = failures == 2
            if (pause and had_preview) or self._cue_reset_failed:
                try:
                    self._mpv.pause = True
                except Exception:
                    pass
        self._update_cue_loop_ui()
        return not getattr(self, "_cue_reset_failed", False)

    def _poll_cue_playback(self):
        if self._disposed or self._cue_playback is None:
            self._cue_poll_id = None
            return False
        self._check_cue_position(self.get_position())
        return self._cue_playback is not None

    def _check_cue_position(self, position):
        preview = self._cue_playback
        if preview is None:
            return
        first, last = preview["bounds"]
        try:
            if not preview["armed"]:
                if abs(position - first) <= 0.05 and not self._mpv.seeking:
                    preview["armed"] = True
                    self._mpv.pause = False
                elif GLib.get_monotonic_time() - preview["requested_at"] > 5_000_000:
                    self.clear_cue_playback(pause=True)
                return
            if not preview["loop"] and position >= last:
                self.clear_cue_playback(pause=True)
                self._mpv.seek(last, reference="absolute", precision="exact")
        except Exception as error:
            logger.warning("Could not update cue playback: %s", error)
            self.clear_cue_playback(pause=True)

    def _refresh_cue_bounds(self):
        preview = self._cue_playback
        if preview is None:
            return
        position = self._selected_position
        if (not self.document or not 0 <= position < len(self.document.entries)
                or self.document.entries[position] is not preview["entry"]):
            self.clear_cue_playback(pause=True)
            return
        try:
            bounds = self._cue_bounds(preview["entry"])
            if bounds != preview["bounds"]:
                preview["bounds"] = bounds
                if preview["loop"]:
                    # Disable both endpoints while changing them to avoid
                    # briefly creating an inverted loop during a timing edit.
                    self._mpv.ab_loop_a = "no"
                    self._mpv.ab_loop_b = bounds[1]
                    self._mpv.ab_loop_a = bounds[0]
                if not bounds[0] <= self.get_position() < bounds[1]:
                    self.play_selected_cue(loop=preview["loop"])
        except Exception as error:
            logger.debug("Cue preview no longer playable: %s", error)
            self.clear_cue_playback(pause=True)

    def _update_cue_loop_ui(self):
        button = getattr(self, "_loop_cue_button", None)
        if button is not None:
            looping = self.cue_looping
            button.set_label(_("Stop Loop") if looping else _("Loop Cue"))
            if looping:
                button.add_css_class("suggested-action")
            else:
                button.remove_css_class("suggested-action")

    # ------------------------------------------------------------------ #
    # mpv property observers
    # ------------------------------------------------------------------ #
    def _on_mpv_time_pos(self, _name, value):
        if value is None or self._disposed:
            return
        value = float(value)
        if not math.isfinite(value):
            return
        self._position_event_serial = getattr(self, "_position_event_serial", 0) + 1
        GLib.idle_add(self._update_position_ui, value,
                      getattr(self, "_seek_generation", 0), self._position_event_serial,
                      priority=GLib.PRIORITY_DEFAULT)

    def _on_mpv_seeking(self, _name, value):
        if getattr(self, "_disposed", False):
            return
        GLib.idle_add(self._on_seek_state_ui, bool(value),
                      getattr(self, "_seek_generation", 0), priority=GLib.PRIORITY_DEFAULT)

    def _on_seek_state_ui(self, seeking, generation):
        if (getattr(self, "_disposed", False)
                or generation != getattr(self, "_seek_generation", 0)
                or getattr(self, "_pending_seek", None) is None):
            return
        if seeking:
            self._pending_seek["saw_seeking"] = True
        else:
            VideoPlayerWidget._poll_seek_completion(self, generation)

    def _on_mpv_duration(self, _name, value):
        if value is None or self._disposed:
            return
        GLib.idle_add(self._set_duration, float(value),
                      getattr(self, "_media_generation", 0), priority=GLib.PRIORITY_DEFAULT)

    def _on_mpv_pause(self, _name, value):
        if self._disposed:
            return
        GLib.idle_add(self._set_pause_ui, bool(value),
                      getattr(self, "_media_generation", 0), priority=GLib.PRIORITY_DEFAULT)

    def _on_mpv_eof(self, _name, value):
        if value and not self._disposed:
            GLib.idle_add(self._on_eof_ui, getattr(self, "_seek_generation", 0),
                          priority=GLib.PRIORITY_DEFAULT)

    def _on_mpv_track_list(self, _name, value):
        if self._disposed:
            return
        GLib.idle_add(self._update_tracks, value or [], priority=GLib.PRIORITY_DEFAULT)

    def _on_mpv_sid(self, _name, value):
        if self._disposed:
            return
        # mpv applies its ``sid=auto`` default *after* the file finishes
        # loading, which would otherwise auto-show an embedded subtitle. When
        # no editor document is loaded and the user has not explicitly picked
        # an embedded track, force the selection back to "none". mpv reports a
        # concrete selected track as a positive integer (and the disabled
        # state as ``False`` / ``"no"``), so only re-disable on a positive
        # selection; setting ``sid=False`` re-fires this observer with
        # ``False`` (which is skipped), so there is no loop.
        if (
            not (self.document and self.document.entries)
            and self._current_subtitle_track < 0
            and isinstance(value, int)
            and value > 0
        ):
            try:
                self._mpv.sid = False
            except Exception:
                pass

    def _update_position_ui(self, pos, generation=None, serial=None):
        if (self._disposed
                or (generation is not None and generation != getattr(self, "_seek_generation", 0))
                or (serial is not None and serial <= getattr(self, "_position_event_floor", 0))):
            return
        if getattr(self, "_pending_seek", None) is not None:
            return
        if getattr(self, "_cue_playback", None) is not None:
            self._check_cue_position(pos)
        if serial is not None:
            self._last_applied_position_serial = max(
                getattr(self, "_last_applied_position_serial", 0), serial
            )
        self._last_actual_position = pos
        VideoPlayerWidget._publish_position(self, pos)

    def _set_duration(self, duration, media_generation=None):
        if (self._disposed or (media_generation is not None
                and media_generation != getattr(self, "_media_generation", 0))):
            return
        self._duration = duration
        time_button = getattr(self, "time_button", None)
        if time_button is not None:
            time_button.set_sensitive(duration > 0 and bool(self._video_path)
                                      and self._pending_load_path is None)
        # Reserve the complete precision before the first seek so the
        # timeline does not shrink when '0:00' becomes '0:03.167'.
        self.time_label.set_width_chars(len(self._format_time(duration)))
        self.time_label.set_text(self._format_time(self.get_position()))
        if getattr(self, "_cue_playback", None) is not None:
            self._refresh_cue_bounds()
        self._timeline.set_duration(duration)
        self.duration_label.set_text(self._format_time(duration))
        self.emit("duration-changed", duration)

    def _set_pause_ui(self, paused, media_generation=None):
        if (self._disposed or (media_generation is not None
                and media_generation != getattr(self, "_media_generation", 0))):
            return
        icon = "media-playback-start-symbolic" if paused else "media-playback-pause-symbolic"
        self.play_button.set_icon_name(icon)
        self.emit("state-changed", not paused)

    def _on_eof_ui(self, generation=None):
        if (self._disposed
                or (generation is not None and generation != getattr(self, "_seek_generation", 0))):
            return
        if getattr(self, "_seek_hold_end", False):
            self.pause()
            if getattr(self, "_pending_seek", None) is None:
                VideoPlayerWidget._publish_position(self, VideoPlayerWidget._read_actual_position(self))
            return
        if getattr(self, "_cue_playback", None) is not None:
            preview = self._cue_playback
            if preview["loop"]:
                self.play_selected_cue(loop=True)
            else:
                end = preview["bounds"][1]
                self.clear_cue_playback(pause=True)
                try:
                    self._mpv.seek(end, reference="absolute", precision="exact")
                except Exception:
                    pass
            return
        try:
            self.seek(0)
            self.pause()
        except Exception:
            pass

    @staticmethod
    def _parse_tracks(track_list):
        """Split an mpv ``track-list`` into (audio, subtitle) info dicts.

        External subtitle tracks are excluded (they are the editor document,
        added separately). Each dict mirrors the keys returned by
        :meth:`get_available_tracks`.
        """
        audio = []
        sub = []
        for t in track_list:
            ttype = t.get("type")
            if ttype == "audio":
                audio.append({
                    "id": t.get("id"),
                    "index": t.get("id"),
                    "title": t.get("title"),
                    "language": t.get("lang"),
                    "codec": t.get("codec"),
                })
            elif ttype == "sub" and not t.get("external"):
                codec = t.get("codec")
                sub.append({
                    "id": t.get("id"),
                    "index": t.get("id"),
                    "title": t.get("title"),
                    "language": t.get("lang"),
                    "codec": codec,
                    "extractable": _mpv_codec_family(codec) is not None,
                })
        return audio, sub

    def _update_tracks(self, track_list):
        if self._disposed:
            return
        self._mpv_track_list = track_list
        self._audio_tracks, self._subtitle_tracks = self._parse_tracks(track_list)
        if (
            getattr(self, "_current_audio_track", -1) < 0
            and not getattr(self, "_audio_muted_explicitly", False)
            and self._audio_tracks
        ):
            for t in track_list:
                if t.get("type") == "audio" and t.get("selected") and t.get("id") is not None:
                    self._current_audio_track = t.get("id")
                    break
        self._tracks_detected = True
        # Notify once per loaded video as soon as the parsed track lists are
        # non-empty, so the window can react to the real track layout instead
        # of polling with timeouts.
        if (
            not self._tracks_ready_emitted
            and (self._audio_tracks or self._subtitle_tracks)
        ):
            self._tracks_ready_emitted = True
            self.emit("tracks-ready")
        # Build the PyAV stream mapping in the background (it opens & probes the
        # file, which must not block the GTK main thread / contend with mpv).
        self._schedule_pyav_mapping()
        # The preview is editor-centric: do not let mpv's "auto" default show an
        # embedded subtitle. This is re-asserted here (not only at load time)
        # because mpv applies its default *after* the file finishes loading,
        # which would override an earlier sid disable set right after loadfile().
        # It is skipped once the user explicitly picks an embedded track or an
        # editor document is loaded (whose external track is selected instead).
        if not (self.document and self.document.entries) and self._current_subtitle_track < 0:
            try:
                self._mpv.sid = False
            except Exception:
                pass
        # Resolve/repair the editor subtitle track id whenever it is still
        # unknown but a document is loaded (e.g. after a (re)load or a swap).
        # Skip when the user explicitly chose an embedded track.
        if (
            self._editor_sub_id is None
            and self._current_subtitle_track < 0
            and self._temp_sub_path
            and self.document
            and self.document.entries
        ):
            self._resolve_editor_sub_id()

    def _schedule_pyav_mapping(self):
        """Build the PyAV stream mappings once per loaded video, off the UI thread."""
        if self._disposed or not self._video_path:
            return
        if not (self._subtitle_tracks or self._audio_tracks):
            return
        if self._pyav_video_path == self._video_path and self._pyav_probe_done:
            return  # already built for this video
        self._pyav_video_path = self._video_path
        sub_snapshot = list(self._subtitle_tracks)
        audio_snapshot = list(self._audio_tracks)
        path = self._video_path
        # Capture the current generation so an older build (started before the
        # tracks were fully populated) cannot clobber this one.
        gen = self._pyav_mapping_gen + 1
        self._pyav_mapping_gen = gen

        def build():
            if self._disposed or self._pyav_mapping_gen != gen:
                return
            sub_map = (
                self._build_pyav_mapping(sub_snapshot, path)
                if sub_snapshot
                else {}
            )
            audio_map = (
                self._build_pyav_audio_map(audio_snapshot, path)
                if audio_snapshot
                else {}
            )
            if (
                not self._disposed
                and self._video_path == path
                and self._pyav_mapping_gen == gen
            ):
                self._pyav_track_map = sub_map
                self._pyav_audio_map = audio_map
                self._pyav_probe_done = True
                # The waveform start waits for the mapping (it must decode
                # the audio stream mpv actually plays); revisit on the UI
                # thread now that stream ids can be resolved.
                GLib.idle_add(self._on_pyav_probe_ready, path)

        threading.Thread(target=build, daemon=True).start()

    def _on_pyav_probe_ready(self, path):
        """UI-thread follow-up after the background stream probe finished."""
        if self._disposed or self._video_path != path:
            return False
        if self.waveform_toggle.get_active():
            self._start_waveform_load()
        return False

    @staticmethod
    def _build_pyav_mapping(sub_tracks, path):
        """Associate each mpv subtitle track with its PyAV container stream.

        Both mpv and PyAV enumerate subtitle streams in container order, so the
        position in each list is the primary key. Language/codec matching is
        only a fallback for when the lists disagree (e.g. a missing stream),
        because matching by language first would collapse several tracks that
        share a language onto the same PyAV stream.
        """
        if not path or not sub_tracks:
            return {}
        try:
            pyav_tracks = list_subtitle_tracks(path)
        except Exception as exc:  # pragma: no cover - depends on file/ffmpeg
            logger.debug(f"Could not list PyAV subtitle tracks: {exc}")
            return {}

        mapping = {}
        for pos, ms in enumerate(sub_tracks):
            lang = (ms.get("language") or "").lower()
            fam = _mpv_codec_family(ms.get("codec"))
            if ms.get("codec") and fam is None:
                continue
            match = None
            # Primary: same position in both subtitle-only, ordered lists.
            if pos < len(pyav_tracks):
                cand = pyav_tracks[pos]
                if fam is None or _family_matches(cand.codec_family, fam):
                    match = cand
            # Fallback: language + codec family match (used when positions
            # disagree, e.g. a stream is missing from one backend).
            if match is None:
                for t in pyav_tracks:
                    if (not lang or (t.language or "").lower() == lang) and (
                        fam is None or _family_matches(t.codec_family, fam)
                    ):
                        match = t
                        break
            if match is not None:
                mapping[pos] = match
        return mapping

    @staticmethod
    def _build_pyav_audio_map(audio_tracks, path):
        """Associate each mpv audio track id with its PyAV container stream.

        Mirrors :meth:`_build_pyav_mapping`: mpv and PyAV enumerate audio
        streams in container order, so the position in both audio-only lists
        is the primary key. Language/codec matching is only a fallback for
        when the lists disagree (mpv's track id is NOT the stream index).
        """
        if not path or not audio_tracks:
            return {}
        try:
            pyav_streams = list_audio_streams(path)
        except Exception as exc:  # pragma: no cover - depends on file/ffmpeg
            logger.debug(f"Could not list PyAV audio streams: {exc}")
            return {}

        mapping = {}
        for pos, mt in enumerate(audio_tracks):
            lang = (mt.get("language") or "").lower()
            codec = (mt.get("codec") or "").lower()
            match = None
            # Primary: same position in both audio-only, ordered lists. The
            # codec must agree when both are known (a disagreement means the
            # lists are not aligned, e.g. a stream missing from one backend).
            if pos < len(pyav_streams):
                cand = pyav_streams[pos]
                if not codec or not cand.codec or cand.codec.lower() == codec:
                    match = cand
            # Fallback: language + codec match (used when positions disagree).
            if match is None:
                for s in pyav_streams:
                    if (not lang or (s.language or "").lower() == lang) and (
                        not codec or (s.codec or "").lower() == codec
                    ):
                        match = s
                        break
            if match is not None:
                mapping[mt.get("id")] = match.index
        return mapping

    # ------------------------------------------------------------------ #
    # Editor subtitle feeding
    # ------------------------------------------------------------------ #
    def _subtitle_suffix(self):
        if self.document and self.document.format in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            return ".ass"
        if self.document and self.document.format == SubtitleFormat.VTT:
            return ".vtt"
        return ".srt"

    def _rewrite_temp_sub(self):
        if not self._temp_sub_path or not self.document:
            return
        try:
            if self.document.format in (SubtitleFormat.ASS, SubtitleFormat.SSA):
                text = ASSParser.serialize(self.document)
            elif self.document.format == SubtitleFormat.VTT:
                text = VTTParser.serialize(self.document)
            else:
                text = SRTParser.serialize(self.document)
            with open(self._temp_sub_path, "w", encoding="utf-8") as fh:
                fh.write(text)
        except Exception as exc:
            logger.error(f"Failed to write subtitle temp file: {exc}")

    def _live_track_list(self):
        """Return the current mpv track-list, preferring the live property.

        The cached ``_mpv_track_list`` is only updated by the observer, which
        lags behind command calls such as ``sub_add``; reading the live
        property avoids acting on a stale list right after an add/remove.
        """
        if self._mpv is None:
            return self._mpv_track_list
        try:
            tl = self._mpv.track_list
            if tl:
                return tl
        except Exception:
            pass
        return self._mpv_track_list

    def _find_editor_sub_id(self):
        """Return the mpv track id of the managed external subtitle, or None.

        Matches on ``external-filename`` exactly, or by basename as a fallback
        in case mpv canonicalises the path (e.g. resolving symlinks).
        """
        if self._temp_sub_path is None:
            return None
        base = os.path.basename(self._temp_sub_path)
        for t in self._live_track_list():
            if t.get("type") == "sub" and t.get("external"):
                fn = t.get("external-filename") or ""
                if fn == self._temp_sub_path or fn.endswith(base):
                    return t.get("id")
        return None

    def _remove_editor_sub(self, remove_temp=False):
        """Remove the editor subtitle track from mpv.

        When *remove_temp* is True the temporary subtitle file is also deleted
        so the next sync recreates it with the correct suffix (used when the
        document format changes, e.g. ASS -> SRT).
        """
        if self._mpv is not None and not self._disposed:
            sid = self._find_editor_sub_id()
            if sid is not None:
                try:
                    self._mpv.sub_remove(sid)
                except Exception as exc:
                    logger.debug(f"mpv sub_remove failed: {exc}")
        self._editor_sub_id = None
        if remove_temp and self._temp_sub_path and os.path.exists(self._temp_sub_path):
            try:
                os.remove(self._temp_sub_path)
            except OSError:
                pass
            self._temp_sub_path = None

    def _select_editor_sub(self):
        """Select the editor subtitle track when no embedded one is chosen."""
        if self._current_subtitle_track < 0 and self._editor_sub_id is not None:
            try:
                self._mpv.sid = self._editor_sub_id
            except Exception:
                pass

    def _sync_editor_sub(self):
        """Create or replace the editor document as an external sub track."""
        if (
            self._mpv is None
            or self._disposed
            or not getattr(self, "_video_path", None)
            or getattr(self, "_pending_load_path", None) is not None
        ):
            return

        if self.document is None or not self.document.entries:
            self._remove_editor_sub(remove_temp=False)
            return

        if self._temp_sub_path is None:
            fd, path = tempfile.mkstemp(suffix=self._subtitle_suffix())
            os.close(fd)
            self._temp_sub_path = path
        self._rewrite_temp_sub()

        # Replace the editor subtitle track with a freshly-added copy of the
        # current document. Re-adding (after removing the previous track) is
        # more reliable than ``sub-reload``, which can silently fail to re-read
        # the file on some mpv builds and leave the preview blank.
        self._remove_editor_sub(remove_temp=False)
        embedded_active = getattr(self, "_current_subtitle_track", -1) >= 0
        try:
            self._mpv.sub_add(
                self._temp_sub_path, "auto" if embedded_active else "select"
            )
        except Exception as exc:
            logger.error(f"mpv sub_add failed: {exc}")
            return
        self._resolve_editor_sub_id()

        # Keep the editor sub selected (unless the user explicitly chose an
        # embedded track) and preserve the user's size preference.
        if embedded_active:
            try:
                self._mpv.sid = self._current_subtitle_track
            except Exception:
                pass
        else:
            self._select_editor_sub()
        try:
            self._mpv.sub_scale = self._load_subtitle_scale_preference()
        except Exception:
            pass

        # Force a repaint so paused previews reflect the change immediately,
        # independent of mpv's update callback firing.
        self.video_area.queue_render()

    def _resolve_editor_sub_id(self):
        if self._temp_sub_path is None:
            return
        self._editor_sub_id = self._find_editor_sub_id()
        if self._editor_sub_id is not None:
            self._select_editor_sub()

    def queue_subtitle_redraw(self):
        """Reload the editor subtitle into mpv, debounced for fast editing."""
        if self._disposed:
            return
        if self._redraw_source is not None:
            GLib.source_remove(self._redraw_source)
        doc = self.document
        delay_ms = (
            _HEAVY_DEBOUNCE_MS
            if doc is not None and len(doc.entries) > _HEAVY_ENTRY_THRESHOLD
            else _DEBOUNCE_MS
        )
        self._redraw_source = GLib.timeout_add(delay_ms, self._do_subtitle_redraw)

    def _do_subtitle_redraw(self):
        self._redraw_source = None
        if self._disposed:
            return False
        self._sync_editor_sub()
        # Timing edits move the timeline's subtitle regions; this debounced
        # redraw is the single cheap refresh point for them.
        self.refresh_timeline_regions()
        return False

    # ------------------------------------------------------------------ #
    # Track selection
    # ------------------------------------------------------------------ #
    def get_available_tracks(self):
        """Return (audio_tracks, subtitle_tracks) lists of info dicts."""
        return (list(self._audio_tracks), list(self._subtitle_tracks))

    def set_audio_track(self, track_index):
        """Select an audio track by mpv track id (-1 disables)."""
        self._audio_muted_explicitly = track_index is None or track_index < 0
        if self._mpv is not None:
            try:
                self._mpv.aid = False if self._audio_muted_explicitly else track_index
            except Exception as exc:
                logger.error(f"set_audio_track failed: {exc}")
            GLib.idle_add(self.video_area.queue_render)
        self._current_audio_track = -1 if self._audio_muted_explicitly else track_index
        # The waveform must show the audible track: regenerate the peaks for
        # the newly selected stream when the strip is enabled.
        self._on_audio_track_changed()

    def _on_audio_track_changed(self):
        """Restart waveform extraction after an audio track switch.

        Goes through the probe-gated start: when the stream mapping is still
        being built the restart waits for it (``_on_pyav_probe_ready`` then
        decodes the newly selected stream), instead of decoding the default
        stream first.
        """
        if self._timeline is None or self._disposed:
            return
        if self._pending_load_path is not None:
            return
        if not self.waveform_toggle.get_active():
            return
        self._start_waveform_load()

    def set_subtitle_track(self, track_index):
        """Select a subtitle track by mpv track id (-1 shows the editor doc)."""
        self._current_subtitle_track = -1 if track_index is None else track_index
        if self._mpv is None:
            return
        if track_index is None or track_index < 0:
            if self._editor_sub_id is not None:
                try:
                    self._mpv.sid = self._editor_sub_id
                except Exception:
                    pass
            else:
                # "None" with no editor document: explicitly disable subtitles
                # (mpv defaults to auto-selecting an embedded track).
                try:
                    self._mpv.sid = False
                except Exception:
                    pass
        else:
            try:
                self._mpv.sid = track_index
            except Exception as exc:
                logger.error(f"set_subtitle_track failed: {exc}")
        GLib.idle_add(self.video_area.queue_render)

    def has_embedded_tracks(self):
        """Return (has_audio, has_subtitles) once tracks are detected."""
        if self._mpv is None or not self._tracks_detected:
            return (False, False)
        return (len(self._audio_tracks) > 0, len(self._subtitle_tracks) > 0)

    @property
    def current_audio_track(self):
        return self._current_audio_track

    @property
    def current_subtitle_track(self):
        return self._current_subtitle_track

    def _local_path(self):
        """Return the local filesystem path for the loaded video, or ``None``."""
        return self._video_path

    @staticmethod
    def _subtitle_track_pos(tracks, track_id):
        """Map an mpv subtitle track ``id`` to its position in *tracks*.

        Track-selection dialogs hand back the mpv track id (``track-list``
        ``id``), which is not the same as the list position, so callers must
        resolve it before indexing ``_subtitle_tracks`` / ``_pyav_track_map``.
        """
        for pos, t in enumerate(tracks):
            if t.get("id") == track_id or t.get("index") == track_id:
                return pos
        return None

    def subtitle_track_format(self, track_id):
        """Return the output format of a subtitle track ('ass'/'ssa'/'srt').

        *track_id* is the mpv subtitle track id (as returned by the selection
        dialog), not a list position.
        """
        pos = self._subtitle_track_pos(self._subtitle_tracks, track_id)
        if pos is None:
            return None
        mapped = self._pyav_track_map.get(pos)
        if mapped is not None:
            return mapped.codec_family
        return _mpv_codec_family(self._subtitle_tracks[pos].get("codec"))

    def extract_subtitle_track(self, track_id, output_path, callback=None):
        """Extract a subtitle track from the video to a file (background).

        *track_id* is the mpv subtitle track id (as returned by the selection
        dialog), not a list position.
        """
        if self._mpv is None or not self._video_path:
            if callback:
                callback(False, _("No video loaded"), None)
            return

        pos = self._subtitle_track_pos(self._subtitle_tracks, track_id)
        if pos is None or pos >= len(self._subtitle_tracks):
            if callback:
                callback(False, _("Invalid track index"), None)
            return

        video_path = self._local_path()
        # Snapshot the track list so the worker thread reads a stable copy.
        sub_tracks_snapshot = list(self._subtitle_tracks)

        def extract_thread():
            # Use the background-built mapping if available, otherwise build it
            # here (still off the UI thread) so extraction works even if the
            # scheduled mapping for this video has not finished yet.
            mapping = self._pyav_track_map
            if not mapping or self._pyav_video_path != video_path:
                mapping = self._build_pyav_mapping(sub_tracks_snapshot, video_path) or {}
            mapped = mapping.get(pos)
            try:
                if mapped is not None:
                    fmt = extract_track(video_path, mapped.index, output_path)
                else:
                    # Fallback: resolve the container stream from the track's
                    # language/codec when no mapping was built.
                    from gsub.extractors import extract_track_by_gst

                    fmt = extract_track_by_gst(
                        video_path, sub_tracks_snapshot[pos], output_path
                    )
                if callback:
                    GLib.idle_add(callback, True, None, fmt)
            except Exception as e:
                logger.error(f"Extraction failed: {e}")
                if callback:
                    GLib.idle_add(callback, False, str(e), None)

        thread = threading.Thread(target=extract_thread, daemon=True)
        thread.start()

    # ------------------------------------------------------------------ #
    # Controls
    # ------------------------------------------------------------------ #
    @staticmethod
    def _disable_menu_button_focus_on_click(button):
        """Prevent mouse clicks from trapping focus on a MenuButton toggle."""
        if button is None:
            return
        button.set_focus_on_click(False)
        child = button.get_first_child()
        if child is not None:
            child.set_focus_on_click(False)

    def _wire_controls(self):
        self._wire_cue_controls()
        for menu_btn in (self.time_button, self.cue_controls_button, self.options_button):
            self._disable_menu_button_focus_on_click(menu_btn)
        from gsub.widgets.timestamp_popover import TimestampPopover

        self.timestamp_popover = TimestampPopover(
            on_seek=self.seek, get_position=self.get_position,
            get_duration=lambda: self._duration if self._duration > 0 else None,
            on_before_open=self._timestamp_navigation_ready)
        self.time_button.set_popover(self.timestamp_popover)
        # Custom timeline (blueprints cannot reference custom widget types,
        # so it is created here and packed into the template's slot).
        self._timeline = TimelineWidget()
        self.timeline_slot.append(self._timeline)
        self._timeline.connect("seek-requested", self._on_timeline_seek_requested)
        self._timeline.connect("position-picked", self._on_timeline_position_picked)
        self._timeline.connect("scrub-started", self._on_timeline_scrub_started)
        self._timeline.connect("scrub-ended", self._on_timeline_scrub_ended)
        # Region interactions are re-emitted for the window to act on (the
        # player has no access to the command manager or the subtitle list).
        self._timeline.connect(
            "region-adjusted",
            lambda _t, position, start_ms, end_ms: self.emit(
                "region-adjusted", position, start_ms, end_ms
            ),
        )
        self._timeline.connect(
            "regions-adjusted",
            lambda _t, adjustments: self.emit("regions-adjusted", adjustments),
        )
        self._timeline.connect(
            "region-selected",
            lambda _t, position: self.emit("region-selected", position),
        )
        self._timeline.connect(
            "region-created",
            lambda _t, start_ms, end_ms: self.emit("region-created", start_ms, end_ms),
        )
        self._timeline.connect("view-changed", lambda _t: self._sync_timeline_scrollbar())

        self._timeline_adjustment = Gtk.Adjustment(
            value=0.0, lower=0.0, upper=0.0,
            step_increment=1.0, page_increment=10.0, page_size=0.0,
        )
        self.timeline_scrollbar.set_adjustment(self._timeline_adjustment)
        self._timeline_adjustment.connect(
            "value-changed", self._on_timeline_scrollbar_changed
        )

        waveform_enabled = self._load_waveform_preference()
        self._timeline.set_waveform_enabled(waveform_enabled)
        self.waveform_toggle.set_active(waveform_enabled)
        self.waveform_toggle.connect("toggled", self._on_waveform_toggled)
        self._waveform_toggle_wired = True

        saved_vol, saved_muted = self._load_volume_preferences()
        self._volume = saved_vol
        self._muted = saved_muted
        self._syncing_volume = True
        try:
            self.volume_scale.set_range(0, 1)
            self.volume_scale.set_value(saved_vol)
            self.mute_button.set_active(saved_muted)
            self._update_mute_icon(saved_muted)
        finally:
            self._syncing_volume = False
        self.volume_scale.connect("value-changed", self._on_volume_changed)
        if self._mpv is not None:
            try:
                self._mpv.volume = saved_vol * 100
                self._mpv.mute = saved_muted
            except Exception:
                pass
        self.tracks_button.connect("clicked", lambda _button: self.options_button.popdown())

        scale_label = Gtk.Label(label=_("Subtitle Size"), xalign=0, margin_top=6)
        scale_label.add_css_class("heading")
        self.options_box.append(scale_label)

        self.subtitle_scale_slider = Gtk.Scale(
            orientation=Gtk.Orientation.HORIZONTAL,
            tooltip_text=_("Subtitle Size (+ / - / 0)"),
        )
        self.subtitle_scale_slider.update_property(
            [Gtk.AccessibleProperty.LABEL], [_("Subtitle Size")]
        )
        self.subtitle_scale_slider.set_range(0.5, 1.5)
        saved_scale = self._load_subtitle_scale_preference()
        self.subtitle_scale_slider.set_value(saved_scale)
        self.subtitle_scale_slider.set_draw_value(True)
        self.subtitle_scale_slider.set_value_pos(Gtk.PositionType.RIGHT)
        self.subtitle_scale_slider.set_digits(2)
        self.subtitle_scale_slider.connect("value-changed", self._on_subtitle_scale_changed)

        self.subtitle_scale_slider.add_mark(0.5, Gtk.PositionType.BOTTOM, None)
        self.subtitle_scale_slider.add_mark(1.0, Gtk.PositionType.BOTTOM, _("Default"))
        self.subtitle_scale_slider.add_mark(1.5, Gtk.PositionType.BOTTOM, None)

        self.options_box.append(self.subtitle_scale_slider)

        reset_button = Gtk.Button(label=_("Reset to Default"))
        reset_button.connect("clicked", lambda b: self.subtitle_scale_slider.set_value(1.0))
        self.options_box.append(reset_button)

        # Apply the initial scale to mpv once available.
        if self._mpv is not None:
            try:
                self._mpv.sub_scale = saved_scale
            except Exception:
                pass

    def _show_error_state(self):
        status_page = Adw.StatusPage()
        status_page.set_icon_name("dialog-error-symbolic")
        status_page.set_title(_("Video Player Unavailable"))
        status_page.set_description(
            _(
                "libmpv is required for video playback. Please install the mpv library (libmpv)."
            )
        )
        status_page.set_vexpand(True)
        if self.video_frame is not None:
            self.video_frame.set_visible(False)
        if self.controls_box is not None:
            self.controls_box.set_visible(False)
            self.seek_bar.set_visible(False)
        self.append(status_page)

    @staticmethod
    def _format_time(seconds: float) -> str:
        total_ms = int(round(float(seconds) * 1000))
        hours, rem = divmod(total_ms, 3_600_000)
        minutes, rem = divmod(rem, 60_000)
        secs, millis = divmod(rem, 1_000)
        if hours > 0:
            return f"{hours}:{minutes:02d}:{secs:02d}.{millis:03d}"
        return f"{minutes}:{secs:02d}.{millis:03d}"

    @Gtk.Template.Callback()
    def on_skip_back(self, _button):
        self.skip(-5000)

    @Gtk.Template.Callback()
    def on_skip_forward(self, _button):
        self.skip(5000)

    @Gtk.Template.Callback()
    def on_frame_back(self, _button):
        self.frame_step(back=True)

    @Gtk.Template.Callback()
    def on_frame_forward(self, _button):
        self.frame_step(back=False)

    @Gtk.Template.Callback()
    def on_play_pause(self, _button):
        self.toggle_play_pause()

    @Gtk.Template.Callback()
    def on_dismiss_media_error(self, _banner):
        self._clear_media_error()

    @Gtk.Template.Callback()
    def on_zoom_in(self, _button):
        timeline = getattr(self, "_timeline", None)
        if timeline is not None:
            timeline.zoom_by(1.25)

    @Gtk.Template.Callback()
    def on_zoom_out(self, _button):
        timeline = getattr(self, "_timeline", None)
        if timeline is not None:
            timeline.zoom_by(1.0 / 1.25)

    @Gtk.Template.Callback()
    def on_zoom_reset(self, _button):
        timeline = getattr(self, "_timeline", None)
        if timeline is not None:
            timeline.reset_zoom()

    @Gtk.Template.Callback()
    def on_speed_pill_clicked(self, _button):
        cur = self._playback_settings
        self.set_playback_settings(
            PlaybackSettings(
                speed=1.0,
                pre_roll_ms=cur.pre_roll_ms,
                post_roll_ms=cur.post_roll_ms,
            )
        )

    @Gtk.Template.Callback()
    def on_sub_visibility_toggled(self, button):
        if getattr(self, "_syncing_sub_visibility", False):
            return
        self.set_subtitle_visibility(button.get_active())

    @Gtk.Template.Callback()
    def on_mute_toggled(self, button):
        if getattr(self, "_syncing_volume", False):
            return
        muted = button.get_active()
        self.set_muted(muted)

    def _on_video_area_clicked(self, _gesture, _n_press, _x, _y):
        self.toggle_play_pause()

    def _sync_timeline_scrollbar(self):
        scrollbar = getattr(self, "timeline_scrollbar", None)
        adj = getattr(self, "_timeline_adjustment", None)
        timeline = getattr(self, "_timeline", None)
        if scrollbar is None or adj is None or timeline is None:
            return
        model = timeline.model
        duration = model.duration
        window = model.window()
        if duration <= 0 or window <= 0 or window >= duration - 1e-6:
            scrollbar.set_visible(False)
            return
        self._syncing_scrollbar = True
        try:
            adj.set_lower(0.0)
            adj.set_upper(duration)
            adj.set_page_size(window)
            adj.set_step_increment(max(0.05, window * 0.1))
            adj.set_page_increment(max(0.1, window * 0.9))
            adj.set_value(model.view_start)
        finally:
            self._syncing_scrollbar = False
        scrollbar.set_visible(True)

    def _on_timeline_scrollbar_changed(self, adj):
        if getattr(self, "_syncing_scrollbar", False):
            return
        timeline = getattr(self, "_timeline", None)
        if timeline is None:
            return
        start = adj.get_value()
        if hasattr(timeline, "scroll_view_to"):
            timeline.scroll_view_to(start)
            return
        model = timeline.model
        window = model.window()
        if model.duration <= 0 or window <= 0:
            return
        model.set_zoom_window(start, start + window)
        timeline.queue_draw()

    def _on_timeline_seek_requested(self, _timeline, seconds):
        # The timeline already throttles drag updates; completion tracking
        # cancels the preceding poll rather than queuing suppression timers.
        self.seek(seconds)

    def _on_timeline_position_picked(self, _timeline, seconds):
        # The requested marker is visible immediately, then reconciled with
        # the decoded frame even when mpv remains paused.
        self.seek(seconds)

    def _on_timeline_scrub_started(self, _timeline):
        self._timeline_scrubbing = True
        self._is_seeking = True

    def _on_timeline_scrub_ended(self, _timeline):
        self._timeline_scrubbing = False
        pending = getattr(self, "_pending_seek", None)
        self._is_seeking = pending is not None
        if pending is not None:
            VideoPlayerWidget._publish_position(self, pending["target"])
        else:
            VideoPlayerWidget._publish_position(self, VideoPlayerWidget._read_actual_position(self))

    # ------------------------------------------------------------------ #
    # Timeline subtitle regions
    # ------------------------------------------------------------------ #
    @staticmethod
    def _regions_from_document(document):
        """Subtitle (start_s, end_s, position) triples for the region strip.

        The position is the entry's index in the document so timeline region
        drags can be routed back to the right entry.
        """
        if document is None:
            return []
        return [
            (s / 1000.0, e / 1000.0, pos)
            for pos, entry in enumerate(document.entries)
            if not getattr(entry, "is_comment", False)
            and (
                e := (et := entry.end_time).hours * 3600000
                + et.minutes * 60000
                + et.seconds * 1000
                + et.milliseconds
            )
            > (
                s := (st := entry.start_time).hours * 3600000
                + st.minutes * 60000
                + st.seconds * 1000
                + st.milliseconds
            )
        ]

    @staticmethod
    def _entry_label_at(document, position: int) -> str:
        if document is None or not (0 <= position < len(document.entries)):
            return ""
        entry = document.entries[position]
        if getattr(entry, "is_comment", False):
            return ""
        fmt = getattr(document, "format", SubtitleFormat.SRT)
        clean = _visible_text(entry.text, fmt).replace("\n", " ").strip()
        return clean[:32] if clean else ""

    @staticmethod
    def _entry_labels_from_document(document):
        if document is None:
            return {}
        labels = {}
        fmt = getattr(document, "format", SubtitleFormat.SRT)
        for pos, entry in enumerate(document.entries):
            if getattr(entry, "is_comment", False):
                continue
            clean = _visible_text(entry.text, fmt).replace("\n", " ").strip()
            if clean:
                labels[pos] = clean[:32]
        return labels

    def refresh_timeline_regions(self):
        """Push the document's regions to the timeline immediately.

        ``_do_subtitle_redraw`` also refreshes them, but only after its
        debounce; timing edits that move regions want the visual update now.
        """
        if self._disposed or self._timeline is None:
            return
        self._timeline.set_subtitle_regions(self._regions_from_document(self.document))
        if hasattr(self._timeline, "set_entry_label_provider"):
            doc = self.document
            if doc is None or not doc.entries:
                self._timeline.set_entry_label_provider(None)
            else:
                self._timeline.set_entry_label_provider(
                    lambda pos, _doc=doc: VideoPlayerWidget._entry_label_at(_doc, pos)
                )
        elif hasattr(self._timeline, "set_entry_labels"):
            if self.document is None or len(self.document.entries) <= _HEAVY_ENTRY_THRESHOLD:
                self._timeline.set_entry_labels(self._entry_labels_from_document(self.document))
            else:
                self._timeline.set_entry_labels({})
        if getattr(self, "_cue_playback", None) is not None:
            self._refresh_cue_bounds()

    def set_selected_positions(self, positions: list[int]):
        """Highlight all selected timeline regions (empty list clears)."""
        clean = [int(p) for p in (positions or ()) if int(p) >= 0]
        primary = clean[0] if clean else -1
        if primary != getattr(self, "_selected_position", -1):
            if getattr(self, "_cue_playback", None) is not None:
                self.clear_cue_playback(pause=True)
            self._selected_position = primary
        if self._timeline is not None:
            if hasattr(self._timeline, "set_selected_positions"):
                self._timeline.set_selected_positions(clean)
            else:
                self._timeline.set_selected_position(primary)

    def set_selected_position(self, position: int):
        """Highlight the timeline region of the selected entry (-1 clears)."""
        self.set_selected_positions([position] if int(position) >= 0 else [])

    def set_timeline_preferences(self, *, snap_enabled: bool = True, auto_follow: bool = True):
        """Apply timeline snapping and playhead auto-follow preferences."""
        timeline = getattr(self, "_timeline", None)
        if timeline is not None:
            if hasattr(timeline, "set_snap_enabled"):
                timeline.set_snap_enabled(snap_enabled)
            if hasattr(timeline, "set_auto_follow"):
                timeline.set_auto_follow(auto_follow)

    def _timestamp_navigation_ready(self):
        return (not self._disposed and self._mpv is not None
                and bool(self._video_path) and self._pending_load_path is None
                and self._duration > 0)

    def show_timestamp_navigation(self):
        """Open the editable target from the readout or the window shortcut."""
        if not self._timestamp_navigation_ready():
            return False
        return self.timestamp_popover.open()

    def _wire_cue_controls(self):
        """Keep cue playback actions and preview settings together."""
        popover = Gtk.Popover()
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                          margin_top=12, margin_bottom=12,
                          margin_start=12, margin_end=12)
        popover.set_child(content)
        title = Gtk.Label(label=_("Cue Playback"), xalign=0)
        title.add_css_class("heading")
        content.append(title)
        playback = Gtk.Box(spacing=6, homogeneous=True)
        playback.append(
            Gtk.Button(
                label=_("Play Cue"),
                action_name="win.play-cue",
                tooltip_text=_("Play once with context (Ctrl+Alt+P)"),
            )
        )
        self._loop_cue_button = Gtk.Button(
            label=_("Loop Cue"),
            action_name="win.loop-cue",
            tooltip_text=_("Loop / stop cue (Ctrl+Alt+L)"),
        )
        playback.append(self._loop_cue_button)
        content.append(playback)
        group = Adw.PreferencesGroup()
        self.playback_speed_row = Adw.SpinRow(
            title=_("Playback Speed"),
            digits=2,
            subtitle=_("1.00 is normal speed"),
            adjustment=Gtk.Adjustment(
                value=self._playback_settings.speed,
                lower=0.25,
                upper=2.0,
                step_increment=0.25,
                page_increment=0.25,
            ),
        )
        self.cue_pre_roll_row = Adw.SpinRow(
            title=_("Lead-in (ms)"),
            adjustment=Gtk.Adjustment(
                value=self._playback_settings.pre_roll_ms,
                lower=0,
                upper=10_000,
                step_increment=100,
                page_increment=500,
            ),
        )
        self.cue_post_roll_row = Adw.SpinRow(
            title=_("Lead-out (ms)"),
            adjustment=Gtk.Adjustment(
                value=self._playback_settings.post_roll_ms,
                lower=0,
                upper=10_000,
                step_increment=100,
                page_increment=500,
            ),
        )
        for row in (self.playback_speed_row, self.cue_pre_roll_row, self.cue_post_roll_row):
            group.add(row)
        content.append(group)
        self.cue_controls_button.set_popover(popover)
        self._updating_playback_settings = False
        for row in (self.playback_speed_row, self.cue_pre_roll_row, self.cue_post_roll_row):
            row.connect("notify::value", self._on_playback_settings_changed)
        if self._mpv is not None:
            try:
                self._mpv.speed = self._playback_settings.speed
            except Exception as error:
                logger.warning("Could not restore playback speed: %s", error)
        self._update_speed_indicator()

    def _update_speed_indicator(self):
        button = getattr(self, "speed_pill_button", None)
        if button is None:
            return
        speed = self._playback_settings.speed
        if abs(speed - 1.0) > 1e-3:
            button.set_label(f"{speed:.2f}×")
            button.set_visible(True)
        else:
            button.set_visible(False)

    @staticmethod
    def _load_playback_settings():
        try:
            return PlaybackSettings.from_preferences(read_preferences())
        except Exception as error:
            logger.warning("Could not load cue playback settings: %s", error)
            return PlaybackSettings()

    def _on_playback_settings_changed(self, *_args):
        if self._updating_playback_settings:
            return
        settings = PlaybackSettings(
            speed=self.playback_speed_row.get_value(),
            pre_roll_ms=int(self.cue_pre_roll_row.get_value()),
            post_roll_ms=int(self.cue_post_roll_row.get_value()))
        if not self.set_playback_settings(settings):
            self._updating_playback_settings = True
            self.playback_speed_row.set_value(self._playback_settings.speed)
            self.cue_pre_roll_row.set_value(self._playback_settings.pre_roll_ms)
            self.cue_post_roll_row.set_value(self._playback_settings.post_roll_ms)
            self._updating_playback_settings = False

    def set_playback_settings(self, settings):
        if not isinstance(settings, PlaybackSettings):
            raise TypeError("Expected playback settings")
        if self._mpv is not None:
            try:
                self._mpv.speed = settings.speed
            except Exception as error:
                logger.warning("Could not set playback speed: %s", error)
                return False
        self._playback_settings = settings
        updating = getattr(self, "_updating_playback_settings", False)
        self._updating_playback_settings = True
        try:
            for name, value in (("playback_speed_row", settings.speed),
                                ("cue_pre_roll_row", settings.pre_roll_ms),
                                ("cue_post_roll_row", settings.post_roll_ms)):
                row = getattr(self, name, None)
                if row is not None:
                    row.set_value(value)
        finally:
            self._updating_playback_settings = updating
        if self._cue_playback is not None:
            self._refresh_cue_bounds()
        self._update_speed_indicator()
        try:
            prefs = read_preferences()
            prefs.update(settings.to_preferences())
            write_preferences(prefs)
        except Exception as error:
            logger.warning("Could not save cue playback settings: %s", error)
        return True

    # ------------------------------------------------------------------ #
    # Waveform
    # ------------------------------------------------------------------ #
    def set_waveform_cache_max_mb(self, max_mb: int):
        """Set the maximum disk cache size (in MB) for waveform peak files."""
        self._waveform_cache_max_bytes = max(10, int(max_mb)) * 1024 * 1024

    def set_waveform_enabled(self, enabled: bool):
        """Enable or disable waveform display and persist preference."""
        enabled = bool(enabled)
        toggle = getattr(self, "waveform_toggle", None)
        timeline = getattr(self, "_timeline", None)
        wired = getattr(self, "_waveform_toggle_wired", False)
        if toggle is not None and toggle.get_active() != enabled:
            toggle.set_active(enabled)
            if wired:
                return
        if timeline is not None:
            timeline.set_waveform_enabled(enabled)
        saver = getattr(
            self,
            "_save_waveform_preference",
            VideoPlayerWidget._save_waveform_preference,
        )
        saver(enabled)

    def _on_waveform_toggled(self, button):
        enabled = button.get_active()
        saver = getattr(
            self,
            "_save_waveform_preference",
            VideoPlayerWidget._save_waveform_preference,
        )
        saver(enabled)
        timeline = getattr(self, "_timeline", None)
        if timeline is not None:
            timeline.set_waveform_enabled(enabled)
        if enabled:
            self._start_waveform_load()
        else:
            self._stop_waveform_load()

    def _start_waveform_load(self):
        """Kick off peak extraction for the current video (when enabled).

        Respects the pending-load pattern: while ``loadfile`` is deferred
        (GLArea not realized yet) no extraction is started; the replayed
        :meth:`load_video` call reaches this point again after the real load.

        The start also waits for the freshly loaded video's PyAV stream
        mapping: the peaks must come from the audio stream mpv actually
        plays, which is only known once the track list has been parsed and
        probed. ``_on_pyav_probe_ready`` re-invokes this when the mapping
        lands, so there is exactly one decode per load.
        """
        if self._disposed or self._timeline is None:
            return
        if self._pending_load_path is not None:
            return
        if not (self.waveform_toggle.get_active() and self._video_path):
            return
        if not self._audio_tracks or not self._audio_mapping_ready():
            # Nothing to decode, or the mpv<->PyAV audio mapping is still
            # being built in the background.
            return
        self._restart_waveform_load()

    def _audio_mapping_ready(self) -> bool:
        """True when the audio stream mapping matches the loaded video."""
        return self._pyav_probe_done and self._pyav_video_path == self._video_path

    def _resolve_waveform_stream_index(self):
        """PyAV stream index of the audio mpv plays (``None`` = default).

        An explicit user selection wins; without one, mpv's own default
        (language heuristics) is read from the live track list. The mpv track
        id is translated to a container stream index through the
        background-built audio mapping; an unmapped/unknown id falls back to
        PyAV's first audio stream.
        """
        if not self._video_path or not self._audio_tracks:
            return None
        track_id = self._current_audio_track
        if track_id is None or track_id < 0:
            track_id = self._selected_audio_track_id()
        if track_id is None:
            return None
        if not self._pyav_audio_map or self._pyav_video_path != self._video_path:
            return None
        return self._pyav_audio_map.get(track_id)

    def _selected_audio_track_id(self):
        """mpv id of the audio track mpv itself selected (``None`` if off)."""
        for t in self._live_track_list():
            if t.get("type") == "audio" and t.get("selected"):
                return t.get("id")
        return None

    def _restart_waveform_load(self):
        """Cancel any running extraction and decode the current audio stream."""
        self._cancel_waveform_loader()
        self._timeline.clear_peaks()
        if hasattr(self._timeline, "set_waveform_error"):
            self._timeline.set_waveform_error(None)
        if hasattr(self._timeline, "set_waveform_progress"):
            self._timeline.set_waveform_progress(0.0)

        max_bytes = getattr(self, "_waveform_cache_max_bytes", None)
        try:
            loader = WaveformLoader(max_disk_cache_bytes=max_bytes)
        except TypeError:
            loader = WaveformLoader()
        self._waveform_loader = loader
        loader.start(
            self._video_path,
            duration_hint=self._duration or None,
            stream_index=self._resolve_waveform_stream_index(),
        )
        self._waveform_poll_id = GLib.timeout_add(
            _WAVEFORM_POLL_MS, self._poll_waveform_loader, loader
        )

    def _stop_waveform_load(self):
        """Cancel any running extraction and drop its peaks."""
        if self._timeline is None:
            return
        self._cancel_waveform_loader()
        self._timeline.clear_peaks()
        if hasattr(self._timeline, "set_waveform_progress"):
            self._timeline.set_waveform_progress(None)
        if hasattr(self._timeline, "set_waveform_error"):
            self._timeline.set_waveform_error(None)

    def _cancel_waveform_loader(self):
        if self._waveform_poll_id is not None:
            GLib.source_remove(self._waveform_poll_id)
            self._waveform_poll_id = None
        if self._waveform_loader is not None:
            self._waveform_loader.cancel()
            self._waveform_loader = None

    def _poll_waveform_loader(self, loader):
        if self._disposed or self._waveform_loader is not loader:
            return False
        if not loader.is_done():
            if hasattr(self._timeline, "set_waveform_progress"):
                self._timeline.set_waveform_progress(loader.get_progress())
            return True
        if hasattr(self._timeline, "set_waveform_progress"):
            self._timeline.set_waveform_progress(None)
        if loader.has_failed():
            if hasattr(self._timeline, "set_waveform_error"):
                self._timeline.set_waveform_error(_("Waveform unavailable"))
        else:
            if hasattr(self._timeline, "set_waveform_error"):
                self._timeline.set_waveform_error(None)
            self._apply_waveform_result(self._timeline, loader.get_result())
        self._waveform_poll_id = None
        self._waveform_loader = None
        return False

    @staticmethod
    def _apply_waveform_result(timeline, result):
        """Hand a finished loader result to the timeline widget.

        Extracted as a helper so the "final peaks for the widget" step can be
        unit-tested without a running player: ``None`` (failed or cancelled
        decode) simply leaves the waveform empty.
        """
        if result is not None:
            peaks, peaks_per_second = result
            timeline.set_peaks(peaks, peaks_per_second)
            timeline.queue_draw()

    @staticmethod
    def _load_waveform_preference() -> bool:
        try:
            value = read_preferences().get("waveform_enabled")
            if value is not None:
                return value.strip().lower() == "true"
        except Exception as e:
            logger.warning(f"Could not load waveform preference: {e}")
        return False

    @staticmethod
    def _save_waveform_preference(value: bool):
        try:
            prefs = read_preferences()
            prefs["waveform_enabled"] = "true" if value else "false"
            write_preferences(prefs)
        except Exception as e:
            logger.error(f"Error saving waveform preference: {e}")

    def set_volume(self, volume: float, muted: bool | None = None):
        """Set player volume (0.0..1.0) and optional mute state, persisting preference."""
        try:
            vol = float(volume)
        except (TypeError, ValueError):
            return
        if not math.isfinite(vol):
            return
        vol = max(0.0, min(1.0, vol))
        self._volume = vol
        if muted is not None:
            self._muted = bool(muted)
        current_muted = getattr(self, "_muted", False)

        self._syncing_volume = True
        try:
            scale = getattr(self, "volume_scale", None)
            if scale is not None:
                scale.set_value(vol)
            if muted is not None:
                VideoPlayerWidget._update_mute_icon(self, current_muted)
                btn = getattr(self, "mute_button", None)
                if btn is not None and btn.get_active() != current_muted:
                    btn.set_active(current_muted)
        finally:
            self._syncing_volume = False

        mpv = getattr(self, "_mpv", None)
        if mpv is not None:
            try:
                mpv.volume = vol * 100
                if muted is not None:
                    mpv.mute = current_muted
            except Exception:
                pass
        VideoPlayerWidget._cancel_pending_volume_save(self)
        saver = getattr(
            self,
            "_save_volume_preferences",
            VideoPlayerWidget._save_volume_preferences,
        )
        saver(vol, current_muted)

    def _cancel_pending_volume_save(self):
        source = getattr(self, "_volume_save_source", None)
        if source is not None:
            self._volume_save_source = None
            GLib.source_remove(source)

    def _schedule_volume_preference_save(self):
        VideoPlayerWidget._cancel_pending_volume_save(self)
        self._volume_save_source = GLib.timeout_add(
            _VOLUME_SAVE_DEBOUNCE_MS,
            VideoPlayerWidget._flush_volume_preferences,
            self,
        )

    def _flush_volume_preferences(self):
        self._volume_save_source = None
        saver = getattr(
            self,
            "_save_volume_preferences",
            VideoPlayerWidget._save_volume_preferences,
        )
        saver(getattr(self, "_volume", 1.0), getattr(self, "_muted", False))
        return False

    def _on_volume_changed(self, scale):
        value = scale.get_value()
        self._volume = value
        if self._mpv is not None:
            try:
                self._mpv.volume = value * 100
            except Exception:
                pass
        if not getattr(self, "_syncing_volume", False):
            VideoPlayerWidget._schedule_volume_preference_save(self)

    def set_muted(self, muted: bool):
        """Mute or unmute player audio and persist preference."""
        self._muted = bool(muted)
        self._update_mute_icon(self._muted)
        btn = getattr(self, "mute_button", None)
        if btn is not None and btn.get_active() != self._muted:
            self._syncing_volume = True
            try:
                btn.set_active(self._muted)
            finally:
                self._syncing_volume = False
        if self._mpv is not None:
            try:
                self._mpv.mute = self._muted
            except Exception:
                pass
        VideoPlayerWidget._cancel_pending_volume_save(self)
        saver = getattr(
            self,
            "_save_volume_preferences",
            VideoPlayerWidget._save_volume_preferences,
        )
        saver(getattr(self, "_volume", 1.0), self._muted)

    def _update_mute_icon(self, muted: bool):
        btn = getattr(self, "mute_button", None)
        if btn is not None:
            btn.set_icon_name(
                "audio-volume-muted-symbolic" if muted else "audio-volume-high-symbolic"
            )

    def set_subtitle_visibility(self, visible: bool):
        """Show or hide subtitles rendered by mpv."""
        visible = bool(visible)
        btn = getattr(self, "sub_visibility_button", None)
        if btn is not None and btn.get_active() != visible:
            self._syncing_sub_visibility = True
            try:
                btn.set_active(visible)
            finally:
                self._syncing_sub_visibility = False
        if self._mpv is not None:
            try:
                self._mpv.sub_visibility = visible
            except Exception:
                pass
            area = getattr(self, "video_area", None)
            if area is not None:
                GLib.idle_add(area.queue_render)

    @staticmethod
    def _load_volume_preferences() -> tuple[float, bool]:
        volume = 1.0
        muted = False
        try:
            prefs = read_preferences()
            raw_vol = prefs.get("player_volume")
            if raw_vol is not None:
                val = float(raw_vol)
                if math.isfinite(val):
                    volume = max(0.0, min(1.0, val))
            raw_muted = prefs.get("player_muted")
            if raw_muted is not None:
                muted = raw_muted.strip().lower() == "true"
        except Exception as e:
            logger.warning(f"Could not load volume preferences: {e}")
        return volume, muted

    @staticmethod
    def _save_volume_preferences(volume: float, muted: bool):
        try:
            prefs = read_preferences()
            prefs["player_volume"] = f"{max(0.0, min(1.0, float(volume))):.2f}"
            prefs["player_muted"] = "true" if muted else "false"
            write_preferences(prefs)
        except Exception as e:
            logger.error(f"Error saving volume preferences: {e}")

    def set_subtitle_scale(self, scale: float):
        """Set subtitle overlay scale (clamped to 0.5..1.5) and persist."""
        try:
            value = float(scale)
        except (TypeError, ValueError):
            return
        if not math.isfinite(value):
            return
        value = max(0.5, min(1.5, value))
        self._syncing_subtitle_scale = True
        try:
            slider = getattr(self, "subtitle_scale_slider", None)
            if slider is not None:
                slider.set_value(value)
        finally:
            self._syncing_subtitle_scale = False
        mpv = getattr(self, "_mpv", None)
        if mpv is not None:
            try:
                mpv.sub_scale = value
            except Exception:
                pass
        saver = getattr(
            self,
            "_save_subtitle_scale_preference",
            VideoPlayerWidget._save_subtitle_scale_preference,
        )
        saver(value)

    def _on_subtitle_scale_changed(self, scale):
        if getattr(self, "_syncing_subtitle_scale", False):
            return
        value = scale.get_value()
        if self._mpv is not None:
            try:
                self._mpv.sub_scale = value
            except Exception:
                pass
        self._save_subtitle_scale_preference(value)

    def _setup_key_controller(self):
        key_controller = Gtk.EventControllerKey()
        key_controller.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_controller)

    def handle_subtitle_scale_key(self, keyval, state) -> bool:
        """Adjust subtitle scale on +, =, -, 0 (and keypad equivalents).

        Validates accelerator modifiers so Ctrl+0 / Alt+- / Super+0 etc.
        never trigger subtitle scaling. SHIFT_MASK is allowed for the main
        keyboard keys (KEY_plus, KEY_equal, KEY_minus, KEY_0) because GDK
        already shift-translates keysyms (e.g. AZERTY Shift+à -> KEY_0,
        QWERTZ Shift+0 -> KEY_equal, while US Shift+0 is KEY_parenright).
        """
        slider = getattr(self, "subtitle_scale_slider", None)
        if slider is None:
            return False
        mods = int(state) & int(Gtk.accelerator_get_default_mod_mask())
        shift = int(Gdk.ModifierType.SHIFT_MASK)
        if (keyval in (Gdk.KEY_plus, Gdk.KEY_equal) and mods in (0, shift)) or (
            keyval == Gdk.KEY_KP_Add and mods == 0
        ):
            current = slider.get_value()
            slider.set_value(min(current + 0.05, 1.5))
            return True
        if (keyval == Gdk.KEY_minus and mods in (0, shift)) or (
            keyval == Gdk.KEY_KP_Subtract and mods == 0
        ):
            current = slider.get_value()
            slider.set_value(max(current - 0.05, 0.5))
            return True
        if (keyval == Gdk.KEY_0 and mods in (0, shift)) or (
            keyval == Gdk.KEY_KP_0 and mods == 0
        ):
            slider.set_value(1.0)
            return True
        return False

    def _on_key_pressed(self, controller, keyval, keycode, state):
        return self.handle_subtitle_scale_key(keyval, state)

    @staticmethod
    def _load_subtitle_scale_preference():
        try:
            raw = read_preferences().get("subtitle_scale")
            if raw is not None:
                try:
                    value = float(raw)
                except (ValueError, IndexError):
                    return 1.0
                value = max(0.5, min(1.5, value))
                # 0.75 was gsub's old "default" (smaller than mpv's
                # true default of 1.0). Migrate that exact value so
                # existing users now match standalone mpv.
                if value == 0.75:
                    return 1.0
                return value
        except Exception as e:
            logger.warning(f"Could not load subtitle scale: {e}")
        return 1.0

    @staticmethod
    def _save_subtitle_scale_preference(value: float):
        try:
            prefs = read_preferences()
            prefs["subtitle_scale"] = f"{value:.2f}"
            write_preferences(prefs)
        except Exception as e:
            logger.error(f"Error saving subtitle scale: {e}")

    def _on_widget_unrealize(self, widget):
        # Tear down mpv and clean up the temporary subtitle file. The mpv
        # render context MUST be freed before the core is terminated, otherwise
        # libmpv aborts (a live render context still references the core). The
        # GLArea child's "unrealize" handler frees it later, so we free it here
        # first to guarantee correct ordering regardless of signal order.
        VideoPlayerWidget._cancel_pending_seek(self)
        self.clear_cue_playback(pause=True)
        if getattr(self, "_volume_save_source", None) is not None:
            VideoPlayerWidget._cancel_pending_volume_save(self)
            VideoPlayerWidget._flush_volume_preferences(self)
        self._disposed = True
        if self._redraw_source is not None:
            GLib.source_remove(self._redraw_source)
            self._redraw_source = None
        self._cancel_waveform_loader()
        if self._render_ctx is not None:
            try:
                self._render_ctx.free()
            except Exception:  # pragma: no cover
                pass
            self._render_ctx = None
        if self._mpv is not None:
            try:
                self._mpv.terminate()
            except Exception:  # pragma: no cover
                pass
            self._mpv = None
        if self._temp_sub_path and os.path.exists(self._temp_sub_path):
            try:
                os.remove(self._temp_sub_path)
            except OSError:  # pragma: no cover
                pass
            self._temp_sub_path = None
        VideoPlayerWidget._cleanup_fonts(self)
