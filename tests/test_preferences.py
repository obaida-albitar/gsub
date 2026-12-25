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
    assert prefs.color_scheme == "system"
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
    assert prefs.spellcheck_enabled is True
    assert prefs.spellcheck_language == "auto"
    assert prefs.default_waveform_enabled is False
    assert prefs.timeline_snap_enabled is True
    assert prefs.timeline_auto_follow is True
    assert prefs.default_volume == 1.0
    assert prefs.waveform_cache_max_mb == 200

    # Invalid/out-of-range values fall back safely or clamp.
    sanitized = AppPreferences.from_dict({
        "color_scheme": "neon",
        "default_new_format": "bogus",
        "default_fontsize": 999999,
        "text_undo_coalesce_ms": -5,
        "spellcheck_enabled": "false",
        "spellcheck_language": "  ",
        "default_volume": "bad",
        "autosave_interval_seconds": 1,
        "subtitle_scale": 5.0,
    })
    assert sanitized.color_scheme == "system"
    assert sanitized.default_new_format == "srt"
    assert sanitized.default_fontsize == 10000
    assert sanitized.text_undo_coalesce_ms == 0
    assert sanitized.spellcheck_enabled is False
    assert sanitized.spellcheck_language == "auto"
    assert sanitized.default_volume == 1.0
    assert sanitized.autosave_interval_seconds == 2
    assert sanitized.subtitle_scale == 1.5
    assert AppPreferences(subtitle_scale=0.1).subtitle_scale == 0.5
    assert AppPreferences(color_scheme="DARK").color_scheme == "dark"
    assert AppPreferences(color_scheme=" Light ").color_scheme == "light"
    assert AppPreferences(color_scheme=123).color_scheme == "system"
    assert AppPreferences(spellcheck_enabled="invalid").spellcheck_enabled is True
    assert AppPreferences(spellcheck_language="AUTO").spellcheck_language == "auto"
    assert AppPreferences(spellcheck_language=" en_US ").spellcheck_language == "en_US"
    assert AppPreferences(spellcheck_language="en US").spellcheck_language == "auto"
    assert AppPreferences(spellcheck_language=123).spellcheck_language == "auto"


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
        color_scheme="dark",
        default_new_format="ass",
        default_encoding="utf-8",
        default_play_res_x=1280,
        default_play_res_y=720,
        spellcheck_enabled=False,
        spellcheck_language="en_GB",
        default_waveform_enabled=False,
        default_volume=0.65,
        player_muted=True,
        quality_settings=QualitySettings(max_cps=18.0, max_lines=3),
    )
    save_preferences(updated, cfg_dir)

    reloaded = load_preferences(cfg_dir)
    assert reloaded == updated
    assert reloaded.spellcheck_enabled is False
    assert reloaded.spellcheck_language == "en_GB"

    # Unrelated config.json and preferences.conf keys stay intact.
    with open(os.path.join(cfg_dir, "config.json"), "r", encoding="utf-8") as f:
        cfg_json = json.load(f)
    assert cfg_json["window_width"] == 1200
    assert cfg_json["last_directory"] == "/tmp"
    assert cfg_json["preferences"]["spellcheck_enabled"] is False
    assert cfg_json["preferences"]["spellcheck_language"] == "en_GB"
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


@pytest.mark.unit
def test_preferences_validates_default_encoding_and_font_types():
    bad = AppPreferences.from_dict({
        "default_encoding": "not-a-real-codec",
        "default_font": ["Arial"],
        "default_new_format": ["ass"],
    })
    assert bad.default_encoding == "auto"
    assert bad.default_font == "Arial"
    assert bad.default_new_format == "srt"

    bad_types = AppPreferences.from_dict({
        "default_encoding": 123,
        "default_font": 456,
    })
    assert bad_types.default_encoding == "auto"
    assert bad_types.default_font == "Arial"

    for enc in ("auto", "AUTO", "utf-8", "utf-8-sig", "cp1256", "shift_jis"):
        prefs = AppPreferences(default_encoding=enc)
        expected = "auto" if enc.lower() == "auto" else enc
        assert prefs.default_encoding == expected


@pytest.mark.unit
def test_load_preferences_respects_live_preferences_conf_updates(tmp_path):
    cfg_dir = str(tmp_path / "gsub")
    base = AppPreferences(
        default_new_format="ass",
        default_volume=0.8,
        player_muted=False,
        default_waveform_enabled=False,
        playback_speed=1.0,
        subtitle_scale=1.0,
    )
    save_preferences(base, cfg_dir)

    # Simulate VideoPlayerWidget writing live updates to preferences.conf
    conf_path = tmp_path / "gsub" / "preferences.conf"
    conf_path.write_text(
        "player_volume=0.35\n"
        "player_muted=true\n"
        "waveform_enabled=true\n"
        "playback_speed=1.25\n"
        "cue_pre_roll_ms=200\n"
        "cue_post_roll_ms=300\n"
        "subtitle_scale=1.2\n"
        "ass_preview_text=KeepMe\n",
        encoding="utf-8",
    )

    # Even if config.json is later rewritten by add_recent_file, live conf wins.
    sample = tmp_path / "sample.srt"
    sample.write_text("", encoding="utf-8")
    add_recent_file(str(sample), "subtitle", config_dir=cfg_dir)

    reloaded = load_preferences(cfg_dir)
    assert reloaded.default_new_format == "ass"
    assert reloaded.default_volume == pytest.approx(0.35)
    assert reloaded.player_muted is True
    assert reloaded.default_waveform_enabled is True
    assert reloaded.playback_speed == pytest.approx(1.25)
    assert reloaded.cue_pre_roll_ms == 200
    assert reloaded.cue_post_roll_ms == 300
    assert reloaded.subtitle_scale == pytest.approx(1.2)


@pytest.mark.unit
def test_atomic_writes_clean_up_temp_files_on_failure(tmp_path, monkeypatch):
    from gsub.preferences import _write_legacy_conf, save_config_dict

    cfg_dir = str(tmp_path / "gsub")
    save_config_dict({"original": True}, cfg_dir)
    _write_legacy_conf({"player_volume": "0.5"}, cfg_dir)

    def fail_replace(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", fail_replace)

    with pytest.raises(OSError, match="simulated replace failure"):
        save_config_dict({"original": False}, cfg_dir)
    with pytest.raises(OSError, match="simulated replace failure"):
        _write_legacy_conf({"player_volume": "0.9"}, cfg_dir)

    # Original files must remain intact and no stray .tmp files left behind.
    with open(os.path.join(cfg_dir, "config.json"), "r", encoding="utf-8") as f:
        assert json.load(f) == {"original": True}
    with open(os.path.join(cfg_dir, "preferences.conf"), "r", encoding="utf-8") as f:
        assert f.read() == "player_volume=0.5\n"
    leftovers = [name for name in os.listdir(cfg_dir) if name.endswith(".tmp")]
    assert leftovers == []
