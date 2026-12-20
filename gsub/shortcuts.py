"""
Single source of truth for keyboard shortcuts.

This table drives both accelerator registration (the main window calls
set_accels_for_action with these) and the shortcuts dialog (dialogs.py
builds its sections from it), so the help overlay can never drift away
from the actually registered key bindings.

Accels use GTK accelerator syntax (see gtk_accelerator_parse); key names
must match gdk_keyval_name exactly, e.g. lowercase "space" and "plus"
rather than "Space" and "+". Entries with action=None describe keys
handled by widget key controllers (video player zoom, search matches);
they are shown in the dialog but never registered as action accels.

Entries flagged ``window_key`` (space, period, comma, the arrow keys,
Delete) are plain keys that must not become application accels at all:
accels win over text input and widget keybindings, so registering them
would steal typing from the text editor (Space, period, Delete) or the
caret (arrows). The window dispatches them itself
from a bubble-phase key controller, which only runs after the focused
widget declined the key — so text widgets consume them for typing while
the rest of the window still gets the shortcut (see
window._setup_window_key_controller). Their accels stay in the table for
display in the dialog; accels_for_action returns [] for them so no accel
is ever registered.

Mouse gestures (timeline scrolling/dragging) have no GTK accelerator
syntax. Their entries carry the closest parseable approximation in
``accels`` — wheel events parse natively ("ScrollUp", "<Ctrl>ScrollUp"),
pointer-button ones via the "Pointer_Button1" keysym — plus a free-form
``gesture`` text ("Ctrl + Drag") the dialog shows as the row subtitle.
An entry may have accels only, a gesture only, or both.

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
    Shortcut("win.new", ("<Ctrl>N",), N_("New"), SECTION_FILE),
    Shortcut("win.open", ("<Ctrl>O",), N_("Open…"), SECTION_FILE),
    Shortcut("win.save", ("<Ctrl>S",), N_("Save"), SECTION_FILE),
    Shortcut("win.save-as", ("<Ctrl><Shift>S",), N_("Save As…"), SECTION_FILE),
    Shortcut("win.preferences", ("<Ctrl>comma",), N_("Preferences…"), SECTION_FILE),
    # Editing
    Shortcut("win.undo", ("<Ctrl>Z",), N_("Undo"), SECTION_EDITING),
    Shortcut("win.redo", ("<Ctrl><Shift>Z", "<Ctrl>Y"), N_("Redo"), SECTION_EDITING),
    Shortcut("win.add-entry", ("<Ctrl><Shift>N",), N_("Add Subtitle"), SECTION_EDITING),
    # Window key: as a plain accel, Delete would win over text input and
    # delete the whole subtitle entry while the user edits text (the same
    # class of problem as space and the arrow keys; see the docstring).
    Shortcut("win.remove-entry", ("Delete",), N_("Remove Subtitle"), SECTION_EDITING,
             window_key=True),
    Shortcut("win.duplicate-entry", ("<Ctrl>D",), N_("Duplicate Subtitle"), SECTION_EDITING),
    Shortcut("win.split-entry", ("<Ctrl><Shift>K",), N_("Split Subtitle at Cursor"), SECTION_EDITING),
    Shortcut("win.merge-entries", ("<Ctrl>M",), N_("Merge Selected Subtitles"), SECTION_EDITING),
    Shortcut("win.rebalance-text", ("<Ctrl><Shift>B",), N_("Rebalance Subtitle Text"), SECTION_EDITING),
    Shortcut("win.quality-check", ("<Ctrl><Shift>Q",), N_("Subtitle Quality Check"), SECTION_EDITING),
    Shortcut("win.move-up", ("<Ctrl>Up",), N_("Move Up"), SECTION_EDITING),
    Shortcut("win.move-down", ("<Ctrl>Down",), N_("Move Down"), SECTION_EDITING),
    Shortcut(None, ("Menu", "<Shift>F10"), N_("Open Subtitle Row Menu"), SECTION_EDITING),
    # Batch: handled by the batch file list's key controller, not action
    # accels. win.remove-entry is a window key (never an accel), and the
    # list's own controller consumes Delete first while it has focus.
    Shortcut("win.batch-add-files", ("<Ctrl><Shift>A",), N_("Batch: Add Subtitle Files…"), SECTION_BATCH),
    Shortcut(None, ("Delete",), N_("Batch: Remove Selected File"), SECTION_BATCH),
    Shortcut(None, ("<Ctrl><Shift>Delete",), N_("Batch: Clear All Files"), SECTION_BATCH),
    # Video
    Shortcut("win.open-video", ("<Ctrl><Shift>O",), N_("Open Video…"), SECTION_VIDEO),
    # Window key: as a plain accel, space would win over text input and
    # steal typing in the subtitle text editor; see the module docstring.
    Shortcut("win.play-pause", ("space",), N_("Play/Pause"), SECTION_VIDEO,
             window_key=True),
    Shortcut("win.toggle-video", ("<Ctrl><Shift>V",), N_("Toggle Video Player"), SECTION_VIDEO),
    Shortcut("win.select-tracks", ("<Ctrl><Shift>T",), N_("Select Audio/Subtitle Tracks…"), SECTION_VIDEO),
    # Handled by the video player's key controller, not an action accel.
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
    Shortcut("win.seek-to-selection", ("<Ctrl>J",), N_("Play from Selected Subtitle"), SECTION_TIMELINE),
    Shortcut("win.go-to-time", ("<Ctrl>G",), N_("Go to Timestamp"), SECTION_TIMELINE),
    Shortcut("win.set-start-here", ("<Ctrl><Alt>S",), N_("Set Subtitle Start at Playhead"), SECTION_TIMELINE),
    Shortcut("win.set-end-here", ("<Ctrl><Alt>E",), N_("Set Subtitle End at Playhead"), SECTION_TIMELINE),
    Shortcut("win.create-cue-at-playhead", ("<Ctrl><Alt>N",), N_("Create Subtitle at Playhead"), SECTION_TIMELINE),
    Shortcut("win.play-cue", ("<Ctrl><Alt>P",), N_("Play Selected Subtitle with Context"), SECTION_VIDEO),
    Shortcut("win.loop-cue", ("<Ctrl><Alt>L",), N_("Loop / Stop Selected Subtitle"), SECTION_VIDEO),
    # Mouse gestures on the timeline widget, documented in the dialog only
    # (see the module docstring about their accel approximations).
    Shortcut(None, ("ScrollUp", "ScrollDown"), N_("Seek 1 s"), SECTION_TIMELINE,
             N_("Scroll Wheel")),
    Shortcut(None, ("<Ctrl>ScrollUp", "<Ctrl>ScrollDown"), N_("Zoom Timeline"),
             SECTION_TIMELINE, N_("Ctrl + Scroll")),
    Shortcut(None, ("<Shift>ScrollUp", "<Shift>ScrollDown"), N_("Pan Timeline"),
             SECTION_TIMELINE, N_("Shift + Scroll; Middle or Right Drag")),
    Shortcut(None, ("Pointer_Button1",), N_("Scrub (Drag)"), SECTION_TIMELINE,
             N_("Left Drag")),
    Shortcut(None, ("<Ctrl>Pointer_Button1",), N_("Move Subtitle"), SECTION_TIMELINE,
             N_("Ctrl + Drag on a subtitle region")),
    Shortcut(None, ("Pointer_Button1",), N_("Resize Subtitle (Start/End)"),
             SECTION_TIMELINE, N_("Drag the selected subtitle's edge handles")),
    Shortcut(None, ("<Ctrl>Pointer_Button1",), N_("Select Subtitle on Timeline"),
             SECTION_TIMELINE, N_("Ctrl + Click")),
    Shortcut(None, ("<Shift>Pointer_Button1",), N_("Create Subtitle on Timeline"),
             SECTION_TIMELINE, N_("Shift + Drag on timeline")),
    # Navigation
    Shortcut("win.home", ("<Ctrl><Shift>H",), N_("Home Screen"), SECTION_NAVIGATION),
    Shortcut("win.find", ("<Ctrl>F",), N_("Find in Subtitles"), SECTION_NAVIGATION),
    Shortcut("win.replace", ("<Ctrl>H",), N_("Find and Replace"), SECTION_NAVIGATION),
    # Handled by the search entry's key controller, not an action accel.
    Shortcut(None, ("Return", "<Shift>Return"),
             N_("Next / Previous Search Match"), SECTION_NAVIGATION),
    Shortcut("win.show-help-overlay", ("<Ctrl>question",), N_("Keyboard Shortcuts"), SECTION_NAVIGATION),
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
