"""GTK widget test for the home screen cards.

Clicking the first card's button must emit ``open-file`` (the window then
navigates to the editor without popping a file chooser) and the batch card
must emit ``open-batch``. Requires a display; skipped automatically when
none is available.
"""

import pytest
from gsub.resources import register_resources

try:
    from gi.repository import Adw, Gdk, Gtk
    register_resources()
    try:
        Gtk.init()
        Adw.init()
    except Exception:
        pass
    _HAS_DISPLAY = Gdk.Display.get_default() is not None
except Exception:  # pragma: no cover - environment without GTK
    _HAS_DISPLAY = False

pytestmark = pytest.mark.skipif(
    not _HAS_DISPLAY, reason="no display available for GTK widget tests"
)


def _make_view():
    from gsub.widgets.home_screen import HomeScreenView

    return HomeScreenView()


def test_start_button_emits_open_file():
    view = _make_view()
    fired = []
    view.connect("open-file", lambda *args: fired.append(True))

    view.open_button.emit("clicked")

    assert fired == [True]


def test_batch_button_emits_open_batch():
    view = _make_view()
    fired = []
    view.connect("open-batch", lambda *args: fired.append(True))

    view.batch_button.emit("clicked")

    assert fired == [True]


def test_start_button_does_not_emit_open_batch():
    view = _make_view()
    fired = []
    view.connect("open-batch", lambda *args: fired.append(True))

    view.open_button.emit("clicked")

    assert fired == []


def test_start_buttons_share_style_and_size():
    view = _make_view()

    assert view.open_button.has_css_class("suggested-action")
    assert view.batch_button.has_css_class("suggested-action")
    assert view.open_button.get_size_request()[0] == 130
    assert view.batch_button.get_size_request()[0] == 130


def test_batch_icon_is_bundled():
    from gsub.resources import install_icons

    install_icons()
    theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
    assert theme.has_icon("gsub-documents-symbolic")
    paintable = theme.lookup_icon(
        "gsub-documents-symbolic",
        None,
        16,
        1,
        Gtk.TextDirection.LTR,
        Gtk.IconLookupFlags.NONE,
    )
    assert paintable is not None
    gfile = paintable.get_file()
    assert gfile is not None
    assert "gsub-documents-symbolic.svg" in (gfile.get_uri() or "")


def test_recent_files_group_visibility_and_activation():
    view = _make_view()
    assert view.recent_group.get_visible() is False

    view.set_recent_files([
        {"path": "/tmp/episode1.ass", "kind": "subtitle", "timestamp": 200.0},
        {"path": "/tmp/movie.mkv", "kind": "video", "timestamp": 100.0},
    ])
    assert view.recent_group.get_visible() is True
    assert len(view._recent_rows) == 2

    activated = []
    cleared = []
    view.connect("recent-file-activated", lambda _v, p, k: activated.append((p, k)))
    view.connect("clear-recent-requested", lambda _v: cleared.append(True))

    view._recent_rows[0].emit("activated")
    view._recent_rows[1].emit("activated")
    view.clear_recent_button.emit("clicked")

    assert activated == [
        ("/tmp/episode1.ass", "subtitle"),
        ("/tmp/movie.mkv", "video"),
    ]
    assert cleared == [True]

    view.set_recent_files([])
    assert view.recent_group.get_visible() is False
    assert view._recent_rows == []
