"""
Single source of truth for keyboard shortcuts.

This table drives both accelerator registration (the main window calls
set_accels_for_action with these) and the shortcuts dialog (dialogs.py
builds its sections from it), so the help overlay can never drift away
from the actually registered key bindings.

Accels use canonical GTK4/GNOME HIG accelerator syntax (see
gtk_accelerator_parse): ``<Primary>`` for the platform primary modifier
(Ctrl on Linux, Cmd on macOS) and lowercase key names matching
gdk_keyval_name, e.g. ``<Primary>s``, ``space``, ``plus``. Entries with
action=None describe keys handled by widget key controllers (video
player zoom, search matches, batch list) or mouse gestures; they are
shown in the dialog but never registered as action accels.

Entries flagged ``window_key`` (space, period, comma, the arrow keys,
Delete) are plain keys that must not become application accels at all:
accels win over text input and widget keybindings, so registering them
would steal typing from the text editor (Space, period, Delete) or the
caret (arrows). The window dispatches playback/seek keys from a
capture-phase key controller guarded against editable widgets, sliders,
open popovers, and open dialogs — so Space/arrows work reliably even
when focus is on a button, menu button, or subtitle list row — while
Delete stays in a bubble-phase controller (see
window._setup_window_key_controller). Their accels stay in the table for
display in the dialog; accels_for_action returns [] for them so no accel
is ever registered.

Mouse gestures (timeline scrolling/dragging) have no GTK accelerator
syntax. Their entries leave ``accels`` empty and carry a human-readable
``gesture`` description ("Ctrl + Drag on a subtitle region") shown as
the row subtitle in the shortcuts dialog without raw X11 keysym badges.

The module deliberately imports no GTK so tests can use it headlessly.
"""

from dataclasses import dataclass


def N_(message: str) -> str:
    """Mark a string literal for xgettext extraction without importing GTK."""
    return message


# Dialog sections, in display order.
SECTION_FILE = N_("File")
SECTION_EDITING = N_("Editing")
SECTION_BATCH = N_("Batch")
SECTION_VIDEO = N_("Video")
SECTION_TIMELINE = N_("Timeline")
SECTION_NAVIGATION = N_("Navigation")

SECTION_ORDER = (SECTION_FILE, SECTION_EDITING, SECTION_BATCH, SECTION_VIDEO,
                 SECTION_TIMELINE, SECTION_NAVIGATION)


@dataclass(frozen=True)
class Shortcut:
    """A single shortcut: one row in the shortcuts dialog.

    Attributes:
        action: Qualified action name (e.g. "win.undo"), or None for
            widget-level keys that are only displayed in the dialog.
        accels: Accel strings in GTK syntax; the first one is the primary.
        title: Human-readable label shown in the shortcuts dialog.
        section: Dialog section (one of the SECTION_* constants).
        gesture: Free display text for mouse gestures ("Ctrl + Drag"),
            rendered as the row subtitle; None for pure key shortcuts.
        window_key: True for keys the window dispatches itself from a
            bubble-phase key controller instead of an application accel
            (plain typable keys like space that would otherwise steal text
            input). Never registered as an accel; the accels stay for the
            dialog display.
    """

    action: str | None
    accels: tuple
    title: str
    section: str
    gesture: str | None = None
    window_key: bool = False


SHORTCUTS = (
    # File
    Shortcut("win.new", ("<Primary>n",), N_("New"), SECTION_FILE),
    Shortcut("win.open", ("<Primary>o",), N_("Open…"), SECTION_FILE),
    Shortcut("win.save", ("<Primary>s",), N_("Save"), SECTION_FILE),
    Shortcut("win.save-as", ("<Primary><Shift>s",), N_("Save As…"), SECTION_FILE),
    Shortcut("win.preferences", ("<Primary>comma",), N_("Preferences…"), SECTION_FILE),
    # Editing
    Shortcut("win.undo", ("<Primary>z",), N_("Undo"), SECTION_EDITING),
    Shortcut("win.redo", ("<Primary><Shift>z", "<Primary>y"), N_("Redo"), SECTION_EDITING),
    Shortcut("win.add-entry", ("<Primary><Shift>n",), N_("Add Subtitle"), SECTION_EDITING),
    # Window key: as a plain accel, Delete would win over text input and
    # delete the whole subtitle entry while the user edits text (the same
    # class of problem as space and the arrow keys; see the docstring).
    Shortcut("win.remove-entry", ("Delete",), N_("Remove Subtitle"), SECTION_EDITING,
             window_key=True),
    Shortcut("win.duplicate-entry", ("<Primary>d",), N_("Duplicate Subtitle"), SECTION_EDITING),
    Shortcut("win.split-entry", ("<Primary><Shift>k",), N_("Split Subtitle at Cursor"), SECTION_EDITING),
    Shortcut("win.merge-entries", ("<Primary>m",), N_("Merge Selected Subtitles"), SECTION_EDITING),
    Shortcut("win.rebalance-text", ("<Primary><Shift>b",), N_("Rebalance Subtitle Text"), SECTION_EDITING),
    Shortcut("win.quality-check", ("<Primary><Shift>q",), N_("Subtitle Quality Check"), SECTION_EDITING),
    Shortcut("win.translate", ("<Primary><Alt>t",), N_("Translate Subtitles"), SECTION_EDITING),
    Shortcut("win.toggle-reference", ("<Primary><Alt>r",), N_("Show / Hide Original Reference"), SECTION_EDITING),
    Shortcut("win.move-up", ("<Primary>Up",), N_("Move Up"), SECTION_EDITING),
    Shortcut("win.move-down", ("<Primary>Down",), N_("Move Down"), SECTION_EDITING),
    Shortcut(None, ("Menu", "<Shift>F10"), N_("Open Subtitle Row Menu"), SECTION_EDITING),
    # Batch: handled by the batch file list's key controller and window-level
    # batch fallback (not action accels).
    Shortcut("win.batch-add-files", ("<Primary><Shift>a",), N_("Batch: Add Subtitle Files…"), SECTION_BATCH),
    Shortcut(None, ("Delete",), N_("Batch: Remove Selected File"), SECTION_BATCH),
    Shortcut(None, ("<Primary><Shift>Delete",), N_("Batch: Clear All Files"), SECTION_BATCH),
    # Video
    Shortcut("win.open-video", ("<Primary><Shift>o",), N_("Open Video…"), SECTION_VIDEO),
    # Window key: as a plain accel, space would win over text input and
    # steal typing in the subtitle text editor; see the module docstring.
    Shortcut("win.play-pause", ("space",), N_("Play/Pause"), SECTION_VIDEO,
             window_key=True),
    Shortcut("win.toggle-video", ("<Primary><Shift>v",), N_("Toggle Video Player"), SECTION_VIDEO),
    Shortcut("win.select-tracks", ("<Primary><Shift>t",), N_("Select Audio/Subtitle Tracks…"), SECTION_VIDEO),
    # Handled by the video player and window key controller, not an action accel.
    Shortcut(None, ("plus", "equal", "minus", "0"),
             N_("Subtitle Size: Increase / Decrease / Reset"), SECTION_VIDEO),
    # Timeline: precise navigation on the custom timeline. The arrow keys
    # are window keys, not accels: as application accels they won over
    # widget keybindings and stole Left/Right from the subtitle text
    # editor's caret (same class of problem as space/period/comma above).
    Shortcut("win.seek-nudge-back", ("Left",), N_("Nudge Back 0.1 s"), SECTION_TIMELINE,
             window_key=True),
    Shortcut("win.seek-nudge-forward", ("Right",), N_("Nudge Forward 0.1 s"), SECTION_TIMELINE,
             window_key=True),
    Shortcut("win.seek-nudge-back-large", ("<Shift>Left",), N_("Jump Back 5 s"), SECTION_TIMELINE,
             window_key=True),
    Shortcut("win.seek-nudge-forward-large", ("<Shift>Right",), N_("Jump Forward 5 s"), SECTION_TIMELINE,
             window_key=True),
    Shortcut("win.frame-step", ("period",), N_("Step One Frame Forward"), SECTION_TIMELINE,
             window_key=True),
    Shortcut("win.frame-back-step", ("comma",), N_("Step One Frame Back"), SECTION_TIMELINE,
             window_key=True),
    Shortcut("win.seek-to-selection", ("<Primary>j",), N_("Jump to Selected Subtitle"), SECTION_TIMELINE),
    Shortcut("win.go-to-time", ("<Primary>g",), N_("Go to Timestamp"), SECTION_TIMELINE),
    Shortcut("win.set-start-here", ("<Primary><Alt>s",), N_("Set Subtitle Start at Playhead"), SECTION_TIMELINE),
    Shortcut("win.set-end-here", ("<Primary><Alt>e",), N_("Set Subtitle End at Playhead"), SECTION_TIMELINE),
    Shortcut("win.create-cue-at-playhead", ("<Primary><Alt>n",), N_("Create Subtitle at Playhead"), SECTION_TIMELINE),
    Shortcut("win.play-cue", ("<Primary><Alt>p",), N_("Play Selected Subtitle with Context"), SECTION_VIDEO),
    Shortcut("win.loop-cue", ("<Primary><Alt>l",), N_("Loop / Stop Selected Subtitle"), SECTION_VIDEO),
    # Mouse gestures on the timeline widget, documented in the dialog via
    # readable subtitles without raw X11 keysym badges.
    Shortcut(None, (), N_("Seek 1 s"), SECTION_TIMELINE,
             N_("Scroll Wheel")),
    Shortcut(None, (), N_("Zoom Timeline"),
             SECTION_TIMELINE, N_("Ctrl + Scroll")),
    Shortcut(None, (), N_("Pan Timeline"),
             SECTION_TIMELINE, N_("Shift + Scroll; Middle or Right Drag")),
    Shortcut(None, (), N_("Scrub (Drag)"), SECTION_TIMELINE,
             N_("Left Drag")),
    Shortcut(None, (), N_("Move Subtitle"), SECTION_TIMELINE,
             N_("Ctrl + Drag on a subtitle region")),
    Shortcut(None, (), N_("Resize Subtitle (Start/End)"),
             SECTION_TIMELINE, N_("Drag the selected subtitle's edge handles")),
    Shortcut(None, (), N_("Select Subtitle on Timeline"),
             SECTION_TIMELINE, N_("Ctrl + Click")),
    Shortcut(None, (), N_("Create Subtitle on Timeline"),
             SECTION_TIMELINE, N_("Shift + Drag on timeline")),
    # Navigation
    Shortcut("win.home", ("<Primary><Shift>h",), N_("Home Screen"), SECTION_NAVIGATION),
    Shortcut("win.find", ("<Primary>f",), N_("Find in Subtitles"), SECTION_NAVIGATION),
    Shortcut("win.replace", ("<Primary>h",), N_("Find and Replace"), SECTION_NAVIGATION),
    # Handled by the search entry's key controller, not an action accel.
    Shortcut(None, ("Return", "<Shift>Return"),
             N_("Next / Previous Search Match"), SECTION_NAVIGATION),
    Shortcut("win.show-help-overlay", ("<Primary>question",), N_("Keyboard Shortcuts"), SECTION_NAVIGATION),
)


def accels_for_action(action):
    """Return the accels registered for an action, or [] if it has none.

    Args:
        action: Qualified action name, e.g. "win.undo". Widget-level
            entries (action=None) and window-key entries (handled by the
            window's key controller, not accels) are never registrable.
    """
    if action is None:
        return []
    for shortcut in SHORTCUTS:
        if shortcut.action == action:
            if shortcut.window_key:
                return []
            return list(shortcut.accels)
    return []


def window_key_entries():
    """Return the entries the window dispatches from its key controller.

    These are the keys that must not be application accels because accels
    win over text input for plain typable keys (see the module docstring).
    The window parses their accels with gtk_accelerator_parse to build its
    (keyval, modifiers) dispatch table.
    """
    return [shortcut for shortcut in SHORTCUTS if shortcut.window_key]


def entries_for_section(section):
    """Return the shortcuts shown in one dialog section, in table order.

    Args:
        section: One of the SECTION_* constants.
    """
    return [shortcut for shortcut in SHORTCUTS if shortcut.section == section]
