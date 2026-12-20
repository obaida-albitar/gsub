"""Gsub package."""

import gettext
import locale
import os
import sys


_translation: gettext.NullTranslations | None = None


def _configured_locale_dir() -> str | None:
    """Return the Meson-configured localedir when running from an install."""
    env_dir = os.environ.get("GSUB_LOCALEDIR")
    if env_dir:
        return env_dir
    try:
        from gsub import _build_config  # type: ignore[attr-defined]
        return getattr(_build_config, "LOCALEDIR", None)
    except ImportError:
        return None


def find_locale_dir() -> str | None:
    """Locate the installed locale directory containing Gsub translations."""
    here = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(here)
    raw_candidates: list[str] = []
    configured = _configured_locale_dir()
    if configured:
        raw_candidates.append(configured)
    raw_candidates.extend([
        os.path.join(project_root, "builddir", "po"),
        os.path.join(project_root, "build", "po"),
        os.path.join(project_root, "_build", "po"),
        os.path.join(project_root, "share", "locale"),
        os.path.join(sys.prefix, "share", "locale"),
    ])
    xdg_data_dirs = os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
    for data_dir in xdg_data_dirs.split(":"):
        if data_dir:
            raw_candidates.append(os.path.join(data_dir, "locale"))
    raw_candidates.extend([
        os.path.expanduser("~/.local/share/locale"),
        "/usr/local/share/locale",
        "/usr/share/locale",
    ])
    seen: set[str] = set()
    for candidate in raw_candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if not os.path.isdir(candidate):
            continue
        try:
            for entry in os.scandir(candidate):
                if entry.is_dir() and os.path.isfile(
                    os.path.join(entry.path, "LC_MESSAGES", "gsub.mo")
                ):
                    return candidate
        except OSError:
            continue
    return None


def get_translation() -> gettext.NullTranslations:
    """Return the cached gettext translation object for domain 'gsub'."""
    global _translation
    if _translation is None:
        bind_locale()
    assert _translation is not None
    return _translation


def bind_locale() -> str | None:
    """Bind gettext domain 'gsub' to the discovered locale directory."""
    global _translation
    localedir = find_locale_dir()
    if localedir is not None:
        gettext.bindtextdomain("gsub", localedir)
    gettext.textdomain("gsub")
    try:
        if localedir is not None and hasattr(locale, "bindtextdomain"):
            locale.bindtextdomain("gsub", localedir)
        if hasattr(locale, "textdomain"):
            locale.textdomain("gsub")
    except Exception:
        pass
    _translation = gettext.translation("gsub", localedir=localedir, fallback=True)
    _translation.install()
    return localedir


bind_locale()

__version__ = "0.9"
__author__ = "Gsub Contributors"
