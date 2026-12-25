"""Unified, GTK-free application preferences and recent-files persistence."""

from __future__ import annotations

import codecs
from dataclasses import asdict, dataclass, field
import json
import math
import os
import tempfile
import time
from typing import Any, Optional

from gsub.quality import QualitySettings
from gsub.translation.models import TranslationSettings

_APP_DIR_NAME = "gsub"
_LEGACY_DIR_NAME = "subtitle-editor"
_CONFIG_FILENAME = "config.json"
_PREFERENCES_FILENAME = "preferences.conf"

VALID_NEW_FORMATS = ("srt", "ass", "ssa", "vtt")
VALID_COLOR_SCHEMES = ("system", "light", "dark")


def get_config_dir(config_dir: Optional[str] = None) -> str:
    """Return the active Gsub configuration directory, creating it if needed."""
    if config_dir is not None:
        os.makedirs(config_dir, exist_ok=True)
        return config_dir
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    path = os.path.join(base, _APP_DIR_NAME)
    os.makedirs(path, exist_ok=True)
    return path


def _legacy_config_dir(active_dir: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(active_dir)), _LEGACY_DIR_NAME)


def load_config_dict(config_dir: Optional[str] = None) -> dict[str, Any]:
    """Read ``config.json`` with read-only fallback to the legacy config dir."""
    active_dir = get_config_dir(config_dir)
    primary = os.path.join(active_dir, _CONFIG_FILENAME)
    candidates = [primary]
    if config_dir is None:
        candidates.append(os.path.join(_legacy_config_dir(active_dir), _CONFIG_FILENAME))
    for path in candidates:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
            except (OSError, json.JSONDecodeError):
                return {}
    return {}


def _atomic_write_text(target: str, content: str) -> None:
    """Write ``content`` to ``target`` atomically via a unique temp file."""
    parent = os.path.dirname(os.path.abspath(target))
    os.makedirs(parent, exist_ok=True)
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent,
            prefix=f".{os.path.basename(target)}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = f.name
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def save_config_dict(config: dict[str, Any], config_dir: Optional[str] = None) -> None:
    """Write ``config.json`` atomically."""
    active_dir = get_config_dir(config_dir)
    target = os.path.join(active_dir, _CONFIG_FILENAME)
    _atomic_write_text(target, json.dumps(config, indent=2))


def _parse_conf_file(path: str) -> dict[str, str]:
    prefs: dict[str, str] = {}
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    if "=" in line:
                        key, val = line.strip().split("=", 1)
                        prefs[key] = val
        except OSError:
            pass
    return prefs


def _read_legacy_conf(config_dir: Optional[str] = None) -> dict[str, str]:
    active_dir = get_config_dir(config_dir)
    candidates = [os.path.join(active_dir, _PREFERENCES_FILENAME)]
    if config_dir is None:
        candidates.append(os.path.join(_legacy_config_dir(active_dir), _PREFERENCES_FILENAME))
    for path in candidates:
        if os.path.exists(path):
            return _parse_conf_file(path)
    return {}


def _write_legacy_conf(prefs: dict[str, str], config_dir: Optional[str] = None) -> None:
    active_dir = get_config_dir(config_dir)
    target = os.path.join(active_dir, _PREFERENCES_FILENAME)
    content = "".join(f"{key}={val}\n" for key, val in prefs.items())
    _atomic_write_text(target, content)


def _coerce_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    return default


def _coerce_int(val: Any, default: int, lo: int, hi: int) -> int:
    if isinstance(val, bool):
        return default
    try:
        parsed = int(round(float(val)))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, parsed))


def _coerce_float(val: Any, default: float, lo: float, hi: float) -> float:
    if isinstance(val, bool):
        return default
    try:
        parsed = float(val)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(parsed):
        return default
    return max(lo, min(hi, parsed))


@dataclass
class AppPreferences:
    """Consolidated user preferences for Gsub."""

    # General
    color_scheme: str = "system"
    default_new_format: str = "srt"
    default_encoding: str = "auto"
    autosave_recovery_enabled: bool = True
    autosave_interval_seconds: int = 10
    recent_files_limit: int = 10

    # ASS Defaults
    default_play_res_x: int = 1920
    default_play_res_y: int = 1080
    default_font: str = "Arial"
    default_fontsize: int = 52

    # Editor
    text_undo_coalesce_ms: int = 1500
    highlight_quality_issues_live: bool = True
    spellcheck_enabled: bool = True
    spellcheck_language: str = "auto"

    # Timeline & Video
    default_waveform_enabled: bool = False
    timeline_snap_enabled: bool = True
    timeline_auto_follow: bool = True
    default_volume: float = 1.0
    waveform_cache_max_mb: int = 200
    playback_speed: float = 1.0
    cue_pre_roll_ms: int = 500
    cue_post_roll_ms: int = 500
    subtitle_scale: float = 1.0
    player_muted: bool = False

    # Quality
    quality_settings: QualitySettings = field(default_factory=QualitySettings)

    # Translation
    translation_settings: TranslationSettings = field(
        default_factory=TranslationSettings
    )

    def __post_init__(self):
        if isinstance(self.color_scheme, str):
            scheme = self.color_scheme.strip().lower()
            self.color_scheme = scheme if scheme in VALID_COLOR_SCHEMES else "system"
        else:
            self.color_scheme = "system"

        if isinstance(self.default_new_format, str):
            fmt = self.default_new_format.strip().lower()
            self.default_new_format = fmt if fmt in VALID_NEW_FORMATS else "srt"
        else:
            self.default_new_format = "srt"

        if isinstance(self.default_encoding, str):
            enc = self.default_encoding.strip()
            if not enc or enc.lower() == "auto":
                self.default_encoding = "auto"
            else:
                try:
                    codecs.lookup(enc)
                except LookupError:
                    self.default_encoding = "auto"
                else:
                    self.default_encoding = enc
        else:
            self.default_encoding = "auto"

        self.autosave_recovery_enabled = _coerce_bool(self.autosave_recovery_enabled, True)
        self.autosave_interval_seconds = _coerce_int(self.autosave_interval_seconds, 10, 2, 3600)
        self.recent_files_limit = _coerce_int(self.recent_files_limit, 10, 0, 50)

        self.default_play_res_x = _coerce_int(self.default_play_res_x, 1920, 16, 16384)
        self.default_play_res_y = _coerce_int(self.default_play_res_y, 1080, 16, 16384)
        if isinstance(self.default_font, str):
            font = self.default_font.strip()
            self.default_font = font if font else "Arial"
        else:
            self.default_font = "Arial"
        self.default_fontsize = _coerce_int(self.default_fontsize, 52, 1, 10000)

        self.text_undo_coalesce_ms = _coerce_int(self.text_undo_coalesce_ms, 1500, 0, 10000)
        self.highlight_quality_issues_live = _coerce_bool(self.highlight_quality_issues_live, True)
        self.spellcheck_enabled = _coerce_bool(self.spellcheck_enabled, True)
        if isinstance(self.spellcheck_language, str):
            lang = self.spellcheck_language.strip()
            if not lang or lang.lower() == "auto" or any(ch.isspace() for ch in lang):
                self.spellcheck_language = "auto"
            else:
                self.spellcheck_language = lang
        else:
            self.spellcheck_language = "auto"

        self.default_waveform_enabled = _coerce_bool(self.default_waveform_enabled, False)
        self.timeline_snap_enabled = _coerce_bool(self.timeline_snap_enabled, True)
        self.timeline_auto_follow = _coerce_bool(self.timeline_auto_follow, True)
        self.default_volume = _coerce_float(self.default_volume, 1.0, 0.0, 1.0)
        self.waveform_cache_max_mb = _coerce_int(self.waveform_cache_max_mb, 200, 10, 5000)
        self.playback_speed = _coerce_float(self.playback_speed, 1.0, 0.25, 2.0)
        self.cue_pre_roll_ms = _coerce_int(self.cue_pre_roll_ms, 500, 0, 10000)
        self.cue_post_roll_ms = _coerce_int(self.cue_post_roll_ms, 500, 0, 10000)
        self.subtitle_scale = _coerce_float(self.subtitle_scale, 1.0, 0.5, 1.5)
        self.player_muted = _coerce_bool(self.player_muted, False)

        if not isinstance(self.quality_settings, QualitySettings):
            self.quality_settings = QualitySettings.from_dict(
                self.quality_settings if isinstance(self.quality_settings, dict) else None
            )

        if not isinstance(self.translation_settings, TranslationSettings):
            self.translation_settings = TranslationSettings.from_dict(
                self.translation_settings
                if isinstance(self.translation_settings, dict)
                else None
            )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["quality_settings"] = self.quality_settings.to_dict()
        data["translation_settings"] = self.translation_settings.to_dict()
        return data

    @classmethod
    def from_dict(cls, values: Optional[dict[str, Any]]) -> "AppPreferences":
        if not isinstance(values, dict):
            return cls()
        defaults = cls()
        q_raw = values.get("quality_settings")
        quality = (
            q_raw
            if isinstance(q_raw, QualitySettings)
            else QualitySettings.from_dict(q_raw if isinstance(q_raw, dict) else None)
        )
        t_raw = values.get("translation_settings")
        translation = (
            t_raw
            if isinstance(t_raw, TranslationSettings)
            else TranslationSettings.from_dict(t_raw if isinstance(t_raw, dict) else None)
        )
        return cls(
            color_scheme=values.get("color_scheme", defaults.color_scheme),
            default_new_format=values.get("default_new_format", defaults.default_new_format),
            default_encoding=values.get("default_encoding", defaults.default_encoding),
            autosave_recovery_enabled=values.get(
                "autosave_recovery_enabled", defaults.autosave_recovery_enabled
            ),
            autosave_interval_seconds=values.get(
                "autosave_interval_seconds", defaults.autosave_interval_seconds
            ),
            recent_files_limit=values.get("recent_files_limit", defaults.recent_files_limit),
            default_play_res_x=values.get("default_play_res_x", defaults.default_play_res_x),
            default_play_res_y=values.get("default_play_res_y", defaults.default_play_res_y),
            default_font=values.get("default_font", defaults.default_font),
            default_fontsize=values.get("default_fontsize", defaults.default_fontsize),
            text_undo_coalesce_ms=values.get(
                "text_undo_coalesce_ms", defaults.text_undo_coalesce_ms
            ),
            highlight_quality_issues_live=values.get(
                "highlight_quality_issues_live", defaults.highlight_quality_issues_live
            ),
            spellcheck_enabled=values.get(
                "spellcheck_enabled", defaults.spellcheck_enabled
            ),
            spellcheck_language=values.get(
                "spellcheck_language", defaults.spellcheck_language
            ),
            default_waveform_enabled=values.get(
                "default_waveform_enabled", defaults.default_waveform_enabled
            ),
            timeline_snap_enabled=values.get(
                "timeline_snap_enabled", defaults.timeline_snap_enabled
            ),
            timeline_auto_follow=values.get(
                "timeline_auto_follow", defaults.timeline_auto_follow
            ),
            default_volume=values.get("default_volume", defaults.default_volume),
            waveform_cache_max_mb=values.get(
                "waveform_cache_max_mb", defaults.waveform_cache_max_mb
            ),
            playback_speed=values.get("playback_speed", defaults.playback_speed),
            cue_pre_roll_ms=values.get("cue_pre_roll_ms", defaults.cue_pre_roll_ms),
            cue_post_roll_ms=values.get("cue_post_roll_ms", defaults.cue_post_roll_ms),
            subtitle_scale=values.get("subtitle_scale", defaults.subtitle_scale),
            player_muted=values.get("player_muted", defaults.player_muted),
            quality_settings=quality,
            translation_settings=translation,
        )


def _overlay_player_conf(prefs: AppPreferences, conf: dict[str, str]) -> AppPreferences:
    """Return a copy of ``prefs`` with present keys from ``conf`` overlaid."""
    if not conf:
        return AppPreferences.from_dict(prefs.to_dict())
    data = prefs.to_dict()
    data["quality_settings"] = prefs.quality_settings
    data["translation_settings"] = prefs.translation_settings
    if "waveform_enabled" in conf:
        data["default_waveform_enabled"] = _coerce_bool(
            conf["waveform_enabled"], prefs.default_waveform_enabled
        )
    if "player_volume" in conf:
        data["default_volume"] = _coerce_float(
            conf["player_volume"], prefs.default_volume, 0.0, 1.0
        )
    if "player_muted" in conf:
        data["player_muted"] = _coerce_bool(
            conf["player_muted"], prefs.player_muted
        )
    if "playback_speed" in conf:
        data["playback_speed"] = _coerce_float(
            conf["playback_speed"], prefs.playback_speed, 0.25, 2.0
        )
    if "cue_pre_roll_ms" in conf:
        data["cue_pre_roll_ms"] = _coerce_int(
            conf["cue_pre_roll_ms"], prefs.cue_pre_roll_ms, 0, 10000
        )
    if "cue_post_roll_ms" in conf:
        data["cue_post_roll_ms"] = _coerce_int(
            conf["cue_post_roll_ms"], prefs.cue_post_roll_ms, 0, 10000
        )
    if "subtitle_scale" in conf:
        data["subtitle_scale"] = _coerce_float(
            conf["subtitle_scale"], prefs.subtitle_scale, 0.5, 1.5
        )
    return AppPreferences.from_dict(data)


def merge_player_conf(
    prefs: AppPreferences,
    conf_path: Optional[str | os.PathLike[str]] = None,
) -> AppPreferences:
    """Overlay present player keys from ``preferences.conf`` onto ``prefs``."""
    if conf_path is None:
        conf = _read_legacy_conf()
    else:
        path_str = os.fspath(conf_path)
        if os.path.isdir(path_str):
            conf = _read_legacy_conf(path_str)
        else:
            conf = _parse_conf_file(path_str)
    return _overlay_player_conf(prefs, conf)


def load_preferences(config_dir: Optional[str] = None) -> AppPreferences:
    """Load unified preferences from ``config.json`` and ``preferences.conf``.

    Live player updates written to the active ``preferences.conf`` take
    precedence over stale player values in ``config.json["preferences"]``
    (matching :func:`merge_player_conf`), while a read-only legacy
    ``subtitle-editor/preferences.conf`` only fills missing keys.
    """
    active_dir = get_config_dir(config_dir)
    config = load_config_dict(config_dir)

    raw_prefs: dict[str, Any] = {}
    if isinstance(config.get("preferences"), dict):
        raw_prefs.update(config["preferences"])

    if "quality_settings" in config and "quality_settings" not in raw_prefs:
        raw_prefs["quality_settings"] = config["quality_settings"]
    if "translation_settings" in config and "translation_settings" not in raw_prefs:
        raw_prefs["translation_settings"] = config["translation_settings"]

    active_conf_path = os.path.join(active_dir, _PREFERENCES_FILENAME)
    if os.path.isfile(active_conf_path):
        base = AppPreferences.from_dict(raw_prefs)
        return _overlay_player_conf(base, _parse_conf_file(active_conf_path))

    if config_dir is None:
        legacy_conf = _parse_conf_file(
            os.path.join(_legacy_config_dir(active_dir), _PREFERENCES_FILENAME)
        )
        if "default_waveform_enabled" not in raw_prefs and "waveform_enabled" in legacy_conf:
            raw_prefs["default_waveform_enabled"] = _coerce_bool(
                legacy_conf["waveform_enabled"], False
            )
        if "default_volume" not in raw_prefs and "player_volume" in legacy_conf:
            raw_prefs["default_volume"] = legacy_conf["player_volume"]
        if "player_muted" not in raw_prefs and "player_muted" in legacy_conf:
            raw_prefs["player_muted"] = legacy_conf["player_muted"]
        if "playback_speed" not in raw_prefs and "playback_speed" in legacy_conf:
            raw_prefs["playback_speed"] = legacy_conf["playback_speed"]
        if "cue_pre_roll_ms" not in raw_prefs and "cue_pre_roll_ms" in legacy_conf:
            raw_prefs["cue_pre_roll_ms"] = legacy_conf["cue_pre_roll_ms"]
        if "cue_post_roll_ms" not in raw_prefs and "cue_post_roll_ms" in legacy_conf:
            raw_prefs["cue_post_roll_ms"] = legacy_conf["cue_post_roll_ms"]
        if "subtitle_scale" not in raw_prefs and "subtitle_scale" in legacy_conf:
            raw_prefs["subtitle_scale"] = legacy_conf["subtitle_scale"]

    return AppPreferences.from_dict(raw_prefs)


def save_preferences(prefs: AppPreferences, config_dir: Optional[str] = None) -> None:
    """Persist unified preferences to ``config.json`` and sync ``preferences.conf``."""
    config = load_config_dict(config_dir)
    prefs_dict = prefs.to_dict()
    quality_dict = prefs_dict.pop("quality_settings")
    translation_dict = prefs_dict.pop("translation_settings")
    config["preferences"] = prefs_dict
    config["quality_settings"] = quality_dict
    config["translation_settings"] = translation_dict
    save_config_dict(config, config_dir)

    # Sync overlapping keys into preferences.conf while preserving existing keys
    # such as ass_preview_text.
    legacy = _read_legacy_conf(config_dir)
    legacy["waveform_enabled"] = "true" if prefs.default_waveform_enabled else "false"
    legacy["player_volume"] = str(prefs.default_volume)
    legacy["player_muted"] = "true" if prefs.player_muted else "false"
    legacy["playback_speed"] = str(prefs.playback_speed)
    legacy["cue_pre_roll_ms"] = str(prefs.cue_pre_roll_ms)
    legacy["cue_post_roll_ms"] = str(prefs.cue_post_roll_ms)
    legacy["subtitle_scale"] = str(prefs.subtitle_scale)
    _write_legacy_conf(legacy, config_dir)


def get_recent_files(
    limit: Optional[int] = None,
    config_dir: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Return deduplicated recent file records from ``config.json``."""
    config = load_config_dict(config_dir)
    raw = config.get("recent_files", [])
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        kind = item.get("kind", "subtitle")
        if not isinstance(path, str) or not path:
            continue
        if kind not in ("subtitle", "video"):
            kind = "subtitle"
        real = os.path.realpath(path)
        if real in seen:
            continue
        seen.add(real)
        ts = item.get("timestamp", 0.0)
        try:
            ts_val = float(ts)
        except (TypeError, ValueError):
            ts_val = 0.0
        result.append({"path": real, "kind": kind, "timestamp": ts_val})
    if limit is not None:
        return result[: max(0, int(limit))]
    return result


def add_recent_file(
    path: str,
    kind: str = "subtitle",
    limit: Optional[int] = None,
    config_dir: Optional[str] = None,
    timestamp: Optional[float] = None,
) -> list[dict[str, Any]]:
    """Record a recently opened/saved subtitle or video file, most recent first."""
    if not path:
        return get_recent_files(limit=limit, config_dir=config_dir)
    if kind not in ("subtitle", "video"):
        raise ValueError(f"Invalid recent file kind: {kind!r}")
    max_items = (
        load_preferences(config_dir).recent_files_limit
        if limit is None
        else max(0, int(limit))
    )
    real = os.path.realpath(path)
    ts = float(time.time() if timestamp is None else timestamp)
    existing = get_recent_files(config_dir=config_dir)
    filtered = [item for item in existing if item["path"] != real]
    updated = ([{"path": real, "kind": kind, "timestamp": ts}] + filtered)[:max_items]
    config = load_config_dict(config_dir)
    config["recent_files"] = updated
    save_config_dict(config, config_dir)
    return updated


def clear_recent_files(config_dir: Optional[str] = None) -> None:
    """Clear the recent files list in ``config.json``."""
    config = load_config_dict(config_dir)
    config["recent_files"] = []
    save_config_dict(config, config_dir)
