"""Pure-logic tests for the desktop entry file.

Asserts the system-integration contract: gsub registers as a handler for the
common video container types (so "Open With" works from file managers) while
keeping the subtitle mime types, and accepts multiple file arguments.
"""

import configparser
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import gsub

DESKTOP_FILE = Path(__file__).parent.parent / "data" / "io.github.obaidaalbitar.gsub.desktop"

VIDEO_MIMES = [
    "video/mp4",
    "video/x-matroska",
    "video/webm",
    "video/x-msvideo",
    "video/quicktime",
    "video/x-flv",
    "video/ogg",
    "video/x-theora+ogg",
]

SUBTITLE_MIMES = [
    "application/x-subrip",
    "text/x-ass",
    "text/x-ssa",
    "text/vtt",
]


def _desktop_section() -> configparser.SectionProxy:
    """Parse the desktop file; raw parser because Exec contains %F."""
    parser = configparser.RawConfigParser()
    parser.read(DESKTOP_FILE)
    return parser["Desktop Entry"]


def _mimetypes() -> set:
    return {m for m in _desktop_section()["MimeType"].split(";") if m}


def test_exec_accepts_file_arguments():
    assert "%F" in _desktop_section()["Exec"]


def test_mimetype_includes_video_types():
    mimes = _mimetypes()
    missing = [m for m in VIDEO_MIMES if m not in mimes]
    assert missing == []


def test_mimetype_keeps_subtitle_types():
    mimes = _mimetypes()
    missing = [m for m in SUBTITLE_MIMES if m not in mimes]
    assert missing == []


def test_entry_is_a_gui_application():
    section = _desktop_section()
    assert section["Type"] == "Application"
    assert section["Terminal"].lower() == "false"


def test_every_blueprint_is_listed_in_meson():
    # The .ui files are gitignored, so CI/Flatpak builds get them only by
    # compiling the .blp names hardcoded in meson.build's blueprint_names.
    # A blueprint missing from that list builds fine locally (stale .ui in
    # the tree) and breaks only the release Flatpak job.
    repo = DESKTOP_FILE.parent.parent
    meson = (repo / "meson.build").read_text(encoding="utf-8")
    listed = set()
    for line in meson.splitlines():
        line = line.strip().strip(",")
        if line.startswith("'") and line.endswith("'"):
            listed.add(line[1:-1])
    blueprints = {p.stem for p in (repo / "data" / "blueprints").glob("*.blp")}
    assert blueprints <= listed, (
        f"blueprints absent from meson.build blueprint_names: "
        f"{sorted(blueprints - listed)}")


def test_release_version_consistency():
    repo = DESKTOP_FILE.parent.parent
    assert gsub.__version__ == "0.9"

    meson_text = (repo / "meson.build").read_text(encoding="utf-8")
    match = re.search(r"^\s*version:\s*'([^']+)'", meson_text, re.MULTILINE)
    assert match is not None
    assert match.group(1) == "0.9"

    metainfo_path = repo / "data" / "io.github.obaidaalbitar.gsub.metainfo.xml"
    root = ET.parse(metainfo_path).getroot()
    releases = root.findall("./releases/release")
    assert releases, "metainfo.xml must contain at least one <release>"
    assert releases[0].attrib.get("version") == "0.9"


def test_desktop_categories_have_single_main_category():
    cats = {c for c in _desktop_section()["Categories"].split(";") if c}
    assert {"GTK", "AudioVideo", "Video", "AudioVideoEditing"} <= cats
    assert "Utility" not in cats
    assert "TextTools" not in cats


def test_readme_references_pyproject_toml_not_setup_py():
    repo = DESKTOP_FILE.parent.parent
    readme = (repo / "README.md").read_text(encoding="utf-8")
    assert "Installed automatically from `pyproject.toml`/`requirements-dev.txt`:" in readme
    assert "Installed automatically from `setup.py`" not in readme


def test_i18n_potfiles_makefile_and_locale_discovery(tmp_path, monkeypatch):
    from gsub import resources

    repo = DESKTOP_FILE.parent.parent
    potfiles = [
        line.strip()
        for line in (repo / "po" / "POTFILES.in").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert "gsub/shortcuts.py" in potfiles
    assert "gsub/widgets/home_screen.py" not in potfiles
    assert "gsub/widgets/style_widgets.py" not in potfiles

    makefile = (repo / "Makefile").read_text(encoding="utf-8")
    assert "--keyword=N_" in makefile
    assert "--keyword=ngettext:1,2" in makefile
    assert '--directory="$$tmpdir"' in makefile

    # Cached translator does not re-scan locale directories on repeated calls.
    t1 = resources.get_translator()
    t2 = resources.get_translator()
    assert t1 == t2

    # Custom configured localedir is discovered by find_locale_dir().
    custom_locale = tmp_path / "custom_locale"
    mo_dir = custom_locale / "de" / "LC_MESSAGES"
    mo_dir.mkdir(parents=True)
    (mo_dir / "gsub.mo").write_bytes(b"")
    monkeypatch.setenv("GSUB_LOCALEDIR", str(custom_locale))
    assert gsub.find_locale_dir() == str(custom_locale)
