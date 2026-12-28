"""
Resource loading helpers for Gsub.

The application bundles all UI templates, the stylesheet, and the icon into a
single gresource (compiled at build time by meson, see data/gsub.gresource.xml).
This module loads and registers that gresource once and exposes convenience
helpers for the rest of the codebase.

Resource base path: /io/github/obaidaalbitar/gsub
Template resource paths follow the convention  /io/github/obaidaalbitar/gsub/<name>.ui
"""

import os

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gio", "2.0")
gi.require_version("Gdk", "4.0")

from gi.repository import Adw, Gio, Gtk, Gdk  # noqa: E402
from gsub import get_translation  # noqa: E402


def N_(message: str) -> str:
    """Mark a string literal for xgettext extraction without translating yet."""
    return message


def get_translator():
    """Return the cached gettext translation function for domain 'gsub'."""
    return get_translation().gettext


def get_ngettext():
    """Return the cached plural gettext function for domain 'gsub'."""
    return get_translation().ngettext

RESOURCE_BASE_PATH = "/io/github/obaidaalbitar/gsub"

# Resource path of the compiled gresource file. When running from the meson
# build tree this resolves to the build dir; when installed it lives in the
# application's libdir. We search a few well-known locations.
_GRESOURCE_FILENAME = "gsub.gresource"

_registered = False


def _candidate_paths() -> list[str]:
    """Locations to search for the compiled gresource bundle."""
    here = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(here)
    dev_and_local = [
        # 1. meson build directories at the project root (preferred for dev,
        #    always reflects the latest compiled .ui templates).
        os.path.join(project_root, "builddir", _GRESOURCE_FILENAME),
        os.path.join(project_root, "build", _GRESOURCE_FILENAME),
        os.path.join(project_root, "_build", _GRESOURCE_FILENAME),
        # 2. Next to the running package (installed alongside).
        os.path.join(here, _GRESOURCE_FILENAME),
        os.path.join(project_root, _GRESOURCE_FILENAME),
    ]
    # 3. Installed datadir via XDG_DATA_DIRS (covers Flatpak's /app/share and
    #    any custom install prefix).
    xdg_data_dirs = os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
    installed = [
        os.path.join(data_dir, "gsub", _GRESOURCE_FILENAME)
        for data_dir in xdg_data_dirs.split(":")
        if data_dir
    ]
    # 4. Well-known absolute locations (fallback when XDG_DATA_DIRS is unset
    #    or unusual).
    fallbacks = [
        os.path.join("/usr/share/gsub", _GRESOURCE_FILENAME),
        os.path.join("/usr/local/share/gsub", _GRESOURCE_FILENAME),
        os.path.join(os.path.expanduser("~/.local/share/gsub"), _GRESOURCE_FILENAME),
        os.path.join("/usr/lib", _GRESOURCE_FILENAME),
        os.path.join("/usr/local/lib", _GRESOURCE_FILENAME),
        os.path.join(os.path.expanduser("~/.local/lib"), _GRESOURCE_FILENAME),
    ]
    # De-duplicate while keeping search order.
    candidates, seen = [], set()
    for path in dev_and_local + installed + fallbacks:
        if path not in seen:
            seen.add(path)
            candidates.append(path)
    return candidates


def register_resources() -> None:
    """Locate, load and register the gresource bundle exactly once.

    Safe to call multiple times. Raises RuntimeError if the gresource cannot be
    found in any known location — this usually means the app was not built with
    meson (see the project README / meson.build).
    """
    global _registered
    if _registered:
        return

    last_error = None
    for path in _candidate_paths():
        if not os.path.exists(path):
            continue
        try:
            resource = Gio.Resource.load(path)
            # Gio.resources_register is the static (module-level) API;
            # the per-instance register() is not bound in PyGObject.
            Gio.resources_register(resource)
            _registered = True
            return
        except Exception as exc:  # noqa: BLE001 - keep trying other paths
            last_error = exc

    raise RuntimeError(
        f"Could not load gresource '{_GRESOURCE_FILENAME}'. "
        f"Build the app with meson first (meson setup build && meson compile -C build). "
        f"Searched: {_candidate_paths()}. Last error: {last_error}"
    )


def template_resource_path(name: str) -> str:
    """Return the gresource path for a template, e.g. 'window' -> '/io/github/obaidaalbitar/gsub/window.ui'."""
    return f"{RESOURCE_BASE_PATH}/{name}.ui"


def install_style_provider(display=None) -> None:
    """Load style.css from the gresource onto the given (or default) display."""
    provider = Gtk.CssProvider()
    provider.load_from_resource(f"{RESOURCE_BASE_PATH}/style.css")
    target = display or Gdk.Display.get_default()
    if target is not None:
        Gtk.StyleContext.add_provider_for_display(
            target, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )


def install_icons(display=None) -> None:
    """Expose the bundled icon theme directory on the given (or default) display.

    The gresource stores app-specific icons under ``icons/<size>/<context>/``
    (e.g. ``icons/scalable/actions/gsub-documents-symbolic.svg``), which is the
    layout GtkIconTheme expects for an added resource path.
    """
    target = display or Gdk.Display.get_default()
    if target is not None:
        theme = Gtk.IconTheme.get_for_display(target)
        theme.add_resource_path(f"{RESOURCE_BASE_PATH}/icons")


_COLOR_SCHEME_MAP = {
    "system": Adw.ColorScheme.DEFAULT,
    "light": Adw.ColorScheme.FORCE_LIGHT,
    "dark": Adw.ColorScheme.FORCE_DARK,
}


def apply_color_scheme(scheme: str) -> None:
    """Apply ``"system"``, ``"light"``, or ``"dark"`` to Libadwaita's StyleManager."""
    if Gdk.Display.get_default() is None:
        return
    manager = Adw.StyleManager.get_default()
    if manager is None:
        return
    key = scheme.strip().lower() if isinstance(scheme, str) else "system"
    manager.set_color_scheme(_COLOR_SCHEME_MAP.get(key, Adw.ColorScheme.DEFAULT))
