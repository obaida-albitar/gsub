"""Gsub package."""

import gettext
import locale
import os
import sys


def find_locale_dir() -> str | None:
    """Locate the installed locale directory containing Gsub translations."""
    here = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(here)
    candidates = [
        os.path.join(project_root, "share", "locale"),
        os.path.join(sys.prefix, "share", "locale"),
    ]
    xdg_data_dirs = os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
    for data_dir in xdg_data_dirs.split(":"):
        if data_dir:
            candidates.append(os.path.join(data_dir, "locale"))
    candidates.extend([
        os.path.expanduser("~/.local/share/locale"),
        "/usr/local/share/locale",
        "/usr/share/locale",
    ])
    for candidate in candidates:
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


def bind_locale() -> str | None:
    """Bind gettext domain 'gsub' to the discovered locale directory."""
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
    gettext.translation("gsub", localedir=localedir, fallback=True).install()
    return localedir


bind_locale()

__version__ = "0.9"
__author__ = "Gsub Contributors"
