#!/usr/bin/env python3
"""
Gsub - Main Entry Point

A modern subtitle editor using GTK 4 and libadwaita.
Supports SRT, ASS/SSA, and WebVTT subtitle formats with full editing capabilities.
"""

import sys
import gi

from gsub.utils import is_video_content_type

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')

from gi.repository import Adw, Gio

# Initialize libadwaita before any widget module is imported. Adw.init()
# registers the libadwaita GTypes with GObject's type system so that
# Gtk.Builder (used by Gtk.Template) can resolve types like AdwToolbarView.
Adw.init()

# Register the compiled gresource bundle before importing the window, since the
# window's Gtk.Template references resource paths that must exist at import time.
from gsub.preferences import load_preferences
from gsub.resources import (
    apply_color_scheme,
    install_icons,
    install_style_provider,
    register_resources,
)

register_resources()

from gsub.window import GsubWindow


class GsubApplication(Adw.Application):
    """Main application class for Gsub."""

    def __init__(self):
        super().__init__(
            application_id='io.github.obaidaalbitar.gsub',
            flags=Gio.ApplicationFlags.HANDLES_OPEN
        )
        self.window = None

    def do_startup(self):
        """Load the stylesheet, icons, and saved color scheme once the display exists."""
        Adw.Application.do_startup(self)
        # Style provider needs a default display, which exists by do_startup.
        install_style_provider()
        install_icons()
        apply_color_scheme(load_preferences().color_scheme)

    def do_activate(self):
        """Called when the application is activated."""
        if not self.window:
            self.window = GsubWindow(application=self)
        self.window.present()

    def do_open(self, files, n_files, hint):
        """Called when the application is asked to open files.

        Videos go to the video player; a single subtitle (or first subtitle
        when paired with a video) opens in the editor; multiple subtitles
        without a video open together in batch mode.
        """
        self.do_activate()
        if not files:
            return
        videos = []
        subtitles = []
        for gfile in files:
            if self._is_video_file(gfile):
                videos.append(gfile)
            else:
                subtitles.append(gfile)

        if videos and subtitles:
            video = videos[0]
            self.window.open_file(
                subtitles[0],
                on_opened=lambda: self.window.open_video(video),
            )
        elif videos:
            self.window.open_video(videos[0])
        elif len(subtitles) == 1:
            self.window.open_file(subtitles[0])
        elif len(subtitles) > 1:
            self.window.open_batch_files(subtitles)

    @staticmethod
    def _is_video_file(gfile) -> bool:
        """Return True when the file's content type is a video type.

        Any failure to query the content type falls back to "not a video" so
        the file is still opened through the regular subtitle path.
        """
        try:
            info = gfile.query_info(
                Gio.FILE_ATTRIBUTE_STANDARD_CONTENT_TYPE,
                Gio.FileQueryInfoFlags.NONE,
                None,
            )
            return is_video_content_type(
                info.get_attribute_string(Gio.FILE_ATTRIBUTE_STANDARD_CONTENT_TYPE))
        except Exception:
            return False


def main():
    """Main entry point for the application."""
    app = GsubApplication()
    return app.run(sys.argv)


if __name__ == '__main__':
    sys.exit(main())
