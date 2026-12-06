"""GTK-free unit tests for unified application preferences and recent files."""

import json
import os

import pytest

from gsub.preferences import (
    AppPreferences,
    add_recent_file,
    clear_recent_files,
    get_recent_files,
    load_preferences,
    merge_player_conf,
    save_preferences,
)
from gsub.quality import QualitySettings


@pytest.mark.unit
def test_app_preferences_defaults_and_validation():
    prefs = AppPreferences()
    assert prefs.default_new_format == "srt"
    assert prefs.default_encoding == "auto"
    assert prefs.autosave_recovery_enabled is True
    assert prefs.autosave_interval_seconds == 10
    assert prefs.recent_files_limit == 10
    assert prefs.default_play_res_x == 1920
    assert prefs.default_play_res_y == 1080
    assert prefs.default_font == "Arial"
    assert prefs.default_fontsize == 52
    assert prefs.text_undo_coalesce_ms == 1500
    assert prefs.highlight_quality_issues_live is True
    assert prefs.default_waveform_enabled is False
    assert prefs.timeline_snap_enabled is True
    assert prefs.timeline_auto_follow is True
    assert prefs.default_volume == 1.0
    assert prefs.waveform_cache_max_mb == 200

    # Invalid/out-of-range values fall back safely or clamp.
    sanitized = AppPreferences.from_dict({
        "default_new_format": "bogus",
        "default_fontsize": 999999,
        "text_undo_coalesce_ms": -5,
        "default_volume": "bad",
        "autosave_interval_seconds": 1,
        "subtitle_scale": 5.0,
    })
    assert sanitized.default_new_format == "srt"
    assert sanitized.default_fontsize == 10000
    assert sanitized.text_undo_coalesce_ms == 0
    assert sanitized.default_volume == 1.0
    assert sanitized.autosave_interval_seconds == 2
    assert sanitized.subtitle_scale == 1.5
    assert AppPreferences(subtitle_scale=0.1).subtitle_scale == 0.5


@pytest.mark.unit
def test_save_and_load_consolidates_config_json_and_preferences_conf(tmp_path):
    cfg_dir = str(tmp_path / "gsub")
    os.makedirs(cfg_dir, exist_ok=True)
    # Seed existing window state and preferences.conf keys that must be preserved.
    with open(os.path.join(cfg_dir, "config.json"), "w", encoding="utf-8") as f:
        json.dump({"window_width": 1200, "last_directory": "/tmp"}, f)
    with open(os.path.join(cfg_dir, "preferences.conf"), "w", encoding="utf-8") as f:
        f.write("ass_preview_text=Sample\nwaveform_enabled=true\n")

    # Initial load picks up waveform_enabled=true from preferences.conf
    loaded_initial = load_preferences(cfg_dir)
    assert loaded_initial.default_waveform_enabled is True

    updated = AppPreferences(
        default_new_format="ass",
        default_encoding="utf-8",
        default_play_res_x=1280,
        default_play_res_y=720,
        default_waveform_enabled=False,
        default_volume=0.65,
        player_muted=True,
        quality_settings=QualitySettings(max_cps=18.0, max_lines=3),
    )
    save_preferences(updated, cfg_dir)

    reloaded = load_preferences(cfg_dir)
    assert reloaded == updated

    # Unrelated config.json and preferences.conf keys stay intact.
    with open(os.path.join(cfg_dir, "config.json"), "r", encoding="utf-8") as f:
        cfg_json = json.load(f)
    assert cfg_json["window_width"] == 1200
    assert cfg_json["last_directory"] == "/tmp"
    assert cfg_json["quality_settings"]["max_cps"] == 18.0

    with open(os.path.join(cfg_dir, "preferences.conf"), "r", encoding="utf-8") as f:
        conf_text = f.read()
    assert "ass_preview_text=Sample" in conf_text
    assert "waveform_enabled=false" in conf_text
    assert "player_volume=0.65" in conf_text
    assert "player_muted=true" in conf_text


@pytest.mark.unit
def test_recent_files_dedup_limit_and_clear(tmp_path):
    cfg_dir = str(tmp_path / "gsub")
    f1 = tmp_path / "a.srt"
    f2 = tmp_path / "b.ass"
    f3 = tmp_path / "c.mkv"
    for p in (f1, f2, f3):
        p.write_text("", encoding="utf-8")

    add_recent_file(str(f1), "subtitle", limit=2, config_dir=cfg_dir, timestamp=1.0)
    add_recent_file(str(f2), "subtitle", limit=2, config_dir=cfg_dir, timestamp=2.0)
    add_recent_file(str(f1), "subtitle", limit=2, config_dir=cfg_dir, timestamp=3.0)
    recent = get_recent_files(config_dir=cfg_dir)
    assert [r["path"] for r in recent] == [os.path.realpath(f1), os.path.realpath(f2)]

    add_recent_file(str(f3), "video", limit=2, config_dir=cfg_dir, timestamp=4.0)
    recent = get_recent_files(config_dir=cfg_dir)
    assert len(recent) == 2
    assert recent[0]["kind"] == "video"
    assert recent[0]["path"] == os.path.realpath(f3)

    clear_recent_files(config_dir=cfg_dir)
    assert get_recent_files(config_dir=cfg_dir) == []


@pytest.mark.unit
def test_merge_player_conf_overlays_and_validates_player_keys(tmp_path):
    conf = tmp_path / "preferences.conf"
    conf.write_text(
        "waveform_enabled=true\n"
        "player_volume=2.5\n"
        "player_muted=true\n"
        "playback_speed=0.1\n"
        "cue_pre_roll_ms=250\n"
        "cue_post_roll_ms=99999\n"
        "subtitle_scale=0.2\n"
        "ass_preview_text=Sample\n",
        encoding="utf-8",
    )
    base = AppPreferences(
        default_new_format="ass",
        default_font="DejaVu Sans",
        default_waveform_enabled=False,
        default_volume=0.8,
        player_muted=False,
        playback_speed=1.0,
        cue_pre_roll_ms=500,
        cue_post_roll_ms=500,
        subtitle_scale=1.0,
    )
    merged = merge_player_conf(base, conf_path=str(conf))
    # Input object is not mutated.
    assert base.default_waveform_enabled is False
    assert base.subtitle_scale == 1.0
    # Unrelated preferences stay intact.
    assert merged.default_new_format == "ass"
    assert merged.default_font == "DejaVu Sans"
    # Present player keys are overlaid and clamped/validated.
    assert merged.default_waveform_enabled is True
    assert merged.default_volume == 1.0
    assert merged.player_muted is True
    assert merged.playback_speed == 0.25
    assert merged.cue_pre_roll_ms == 250
    assert merged.cue_post_roll_ms == 10000
    assert merged.subtitle_scale == 0.5

    # Missing conf file returns an equal copy without error.
    assert merge_player_conf(base, conf_path=str(tmp_path / "missing.conf")) == base
