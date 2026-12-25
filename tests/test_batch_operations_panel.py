"""
GTK widget tests for the batch operations panel and the batch file list.

These require a display (GTK cannot construct template widgets headless). They
are skipped automatically when no ``Gdk.Display`` is available, so they don't
break headless CI. The gresource bundle must be built (``meson compile``).
"""

import pytest

from gsub.models import ASSStyle, SubtitleDocument, SubtitleFormat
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


def _ass_doc(name="Default", fontsize=20):
    doc = SubtitleDocument(format=SubtitleFormat.ASS)
    doc.styles = [ASSStyle(name=name, fontsize=fontsize)]
    return doc


def _make_panel():
    from gsub.widgets.batch_operations_panel import BatchOperationsPanel

    return BatchOperationsPanel()


# --- BatchOperationsPanel ---------------------------------------------------

def test_panel_instantiates():
    panel = _make_panel()
    assert panel is not None


def test_panel_has_no_font_size_group_leftover():
    panel = _make_panel()
    # The old Font Size section was merged into Style Properties.
    assert not hasattr(panel, "font_size_row")
    assert not hasattr(panel, "style_combo_row")


def test_set_style_props_styles_feeds_editor():
    panel = _make_panel()
    panel.set_style_props_styles([
        ASSStyle(name="Default", fontsize=20),
        ASSStyle(name="Sign", fontsize=30),
    ])
    # No single-style source in the panel: "Selected style" hidden, All default.
    assert panel.style_props.target_one_row.get_visible() is False
    assert panel.style_props.get_target_styles() == ["Default", "Sign"]


def test_set_style_props_styles_empty():
    panel = _make_panel()
    panel.set_style_props_styles([])
    assert panel.style_props.get_target_styles() == []
    assert panel.has_style_props_change() is False


def test_has_style_props_change_needs_property_tick():
    panel = _make_panel()
    panel.set_style_props_styles([ASSStyle(name="Default", fontsize=20)])

    # Targets (All) but no property ticked yet.
    assert panel.has_style_props_change() is False

    panel.style_props.fontsize_check.set_active(True)
    panel.style_props.fontsize_row.set_value(24)
    assert panel.has_style_props_change() is True


def test_has_resolution_change():
    panel = _make_panel()
    panel.res_enable_switch.set_active(True)
    panel.res_width_row.set_value(0)
    panel.res_height_row.set_value(1080)
    assert panel.has_resolution_change() is False
    panel.res_width_row.set_value(1920)
    assert panel.has_resolution_change() is True


def test_get_summary():
    panel = _make_panel()
    panel.offset_row.set_value(1000)
    panel.res_enable_switch.set_active(True)
    panel.res_width_row.set_value(1920)
    panel.res_height_row.set_value(1080)
    panel.set_style_props_styles([ASSStyle(name="Default", fontsize=20)])
    panel.style_props.fontsize_check.set_active(True)
    panel.style_props.fontsize_row.set_value(24)

    summary = panel.get_summary()
    assert "Time shift: +1000ms" in summary
    assert "Resolution: 1920x1080" in summary
    assert any(line.startswith("Style properties: Font Size on 1 style") for line in summary)


def test_reset_clears_state():
    panel = _make_panel()
    panel.offset_row.set_value(1000)
    panel.res_enable_switch.set_active(True)
    panel.res_width_row.set_value(1920)
    panel.res_height_row.set_value(1080)
    panel.set_style_props_styles([ASSStyle(name="Default", fontsize=20)])
    panel.style_props.fontsize_check.set_active(True)

    panel.reset()

    assert int(panel.offset_row.get_value()) == 0
    assert panel.res_enable_switch.get_active() is False
    assert panel.has_style_props_change() is False
    assert panel.has_any_operation() is False


def test_operations_changed_emitted_on_toggle():
    panel = _make_panel()
    emitted = []

    def _on_changed(*args):
        emitted.append(True)

    panel.connect("operations-changed", _on_changed)
    panel.res_enable_switch.set_active(True)
    assert emitted  # at least one emission


# --- BatchFileList.update_ui (regression for the original `fmt` NameError) --

def test_batch_file_list_update_ui_no_name_error():
    from gsub.widgets.batch_file_list import BatchFileList

    file_list = BatchFileList()
    docs = [
        _ass_doc("Default", 20),
        _ass_doc("Sign", 30),
    ]
    for i, doc in enumerate(docs):
        file_list.add_file(doc, f"/tmp/file_{i}.ass")

    # Must not raise NameError: name 'fmt' is not defined.
    file_list.update_ui()

    badge = file_list.format_badge.get_label()
    assert "Default" in badge or "All" in badge


# --- BatchFileList removal (context menu / Delete shortcuts) ----------------

def _make_file_list(count=2):
    from gsub.widgets.batch_file_list import BatchFileList

    file_list = BatchFileList()
    for i in range(count):
        file_list.add_file(_ass_doc(), f"/tmp/file_{i}.ass")
    return file_list


def test_remove_file_emits_files_changed_and_updates_ui():
    file_list = _make_file_list(2)
    emitted = []
    file_list.connect('files-changed', lambda *a: emitted.append(True))

    file_list.remove_file(file_list._files[0])

    assert emitted
    assert file_list.file_count == 1
    assert file_list._files[0].file_path == '/tmp/file_1.ass'


def test_remove_selected_removes_selection_item():
    file_list = _make_file_list(3)
    file_list._selection.select_item(1, True)

    file_list.remove_selected()

    assert file_list.file_count == 2
    assert [f.file_path for f in file_list._files] == [
        '/tmp/file_0.ass', '/tmp/file_2.ass']


def test_clear_empties_list_and_switches_to_empty_page():
    file_list = _make_file_list(2)
    file_list.clear()
    assert file_list.file_count == 0
    assert file_list.stack.get_visible_child_name() == 'empty'


def test_clear_all_without_modified_files_clears_immediately():
    file_list = _make_file_list(2)
    file_list._request_clear_all()
    assert file_list.file_count == 0


def test_clear_all_with_unsaved_changes_waits_for_confirmation():
    file_list = _make_file_list(2)
    file_list._files[0].modified = True
    # The confirmation dialog is async; without a running main loop (and a
    # user clicking "Remove All") nothing may be cleared yet.
    file_list._request_clear_all()
    assert file_list.file_count == 2


def test_delete_key_removes_selected_file():
    file_list = _make_file_list(2)
    file_list._selection.select_item(1, True)

    assert file_list._on_key_pressed(None, Gdk.KEY_Delete, 0, 0) is True
    assert file_list.file_count == 1
    assert [f.file_path for f in file_list._files] == ['/tmp/file_0.ass']


def test_ctrl_shift_delete_requests_clear_all():
    file_list = _make_file_list(2)
    requested = []
    file_list._request_clear_all = lambda: requested.append(True)

    file_list._on_key_pressed(
        None, Gdk.KEY_Delete, 0,
        Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK)

    assert requested


def test_delete_key_on_empty_list_is_ignored():
    file_list = _make_file_list(0)
    assert file_list._on_key_pressed(None, Gdk.KEY_Delete, 0, 0) is False


def test_row_get_item_tracks_binding():
    from gsub.widgets.batch_file_list import BatchFileRow

    row = BatchFileRow()
    assert row.get_item() is None

    item = _make_file_list(1)._files[0]
    row.bind(item, lambda *a: None)
    assert row.get_item() is item

    row.unbind()
    assert row.get_item() is None


def test_mapped_batch_row_focuses_checkbox_and_keeps_it_interactive(capfd):
    from gi.repository import GLib
    from gsub.widgets.batch_file_list import BatchFileRow

    file_list = _make_file_list(1)
    window = Gtk.Window()
    window.set_child(file_list)
    context = GLib.MainContext.default()

    def pump():
        for _ in range(20):
            context.iteration(False)

    def descendants(widget):
        child = widget.get_first_child()
        while child is not None:
            yield child
            yield from descendants(child)
            child = child.get_next_sibling()

    capfd.readouterr()
    try:
        window.present()
        pump()
        assert window.get_mapped()
        row = next(widget for widget in descendants(file_list.list_view)
                   if isinstance(widget, BatchFileRow))
        assert isinstance(row, Gtk.Box)
        assert not isinstance(row, Adw.ActionRow)
        assert row.grab_focus()
        pump()
        assert window.get_focus() is row.check
        assert row.check.get_can_focus()
        assert file_list.get_selected_files() == file_list.get_all_files()

        # CheckButton's activation is the same action used by Space when it
        # has keyboard focus; row focus must not disable this interaction.
        assert row.check.activate()
        pump()
        assert file_list.get_selected_files() == []
    finally:
        window.destroy()
        pump()
    err = capfd.readouterr().err
    assert "gtk_list_box_row_grab_focus" not in err
    assert "Adwaita-WARNING" not in err
    assert "can only be placed into GtkListBox" not in err


def test_batch_file_list_select_all_deselect_all_duplicate_and_signals():
    from gsub.widgets.batch_file_list import BatchFileRow

    file_list = _make_file_list(2)
    selection_events = []
    add_requests = []
    open_requests = []
    file_list.connect("selection-changed", lambda *a: selection_events.append(True))
    file_list.connect("add-files-requested", lambda *a: add_requests.append(True))
    file_list.connect("open-in-editor", lambda _fl, item: open_requests.append(item))

    assert file_list.has_file("/tmp/file_0.ass") is True
    assert file_list.has_file("/tmp/missing.ass") is False

    file_list.deselect_all()
    assert file_list.get_selected_files() == []
    assert len(selection_events) == 1

    file_list.select_all()
    assert len(file_list.get_selected_files()) == 2
    assert len(selection_events) == 2

    file_list.add_files_button.emit("clicked")
    assert add_requests == [True]

    file_list._selection.select_item(0, True)
    file_list._open_selected_in_editor()
    assert open_requests == [file_list._files[0]]

    # BatchFileRow updates title/subtitle on file_path change & guards bind() toggle
    row = BatchFileRow()
    item = file_list._files[0]
    item.selected = False
    before_count = len(selection_events)
    row.bind(item, lambda _it: selection_events.append("spurious"))
    assert len(selection_events) == before_count
    item.file_path = "/tmp/renamed_ep01.ass"
    assert row.get_title() == "renamed_ep01.ass"
    assert row.get_subtitle() == "/tmp/renamed_ep01.ass"
    row.unbind()


def test_batch_operations_panel_new_operations_and_reset():
    panel = _make_panel()
    panel.set_style_props_styles([ASSStyle(name="Default", fontsize=20), ASSStyle(name="Sign", fontsize=30)])
    assert panel.get_target_format() is None
    assert panel.get_assign_style() is None

    panel.target_format_row.set_selected(4)  # VTT
    assert panel.get_target_format() == SubtitleFormat.VTT
    assert panel.has_target_format_change() is True

    panel.assign_style_row.set_selected(2)  # Sign
    assert panel.get_assign_style() == "Sign"
    assert panel.has_assign_style_change() is True
    assert panel.has_any_operation() is True

    summary = panel.get_summary()
    assert "Convert format: VTT" in summary
    assert "Assign style: Sign" in summary

    triggered = []
    panel.connect("find-replace-requested", lambda *a: triggered.append(True))
    panel.find_replace_row.emit("activated")
    assert triggered == [True]

    panel.reset()
    assert panel.get_target_format() is None
    assert panel.get_assign_style() is None
    assert int(panel.res_width_row.get_value()) == 1920
    assert int(panel.res_height_row.get_value()) == 1080
    assert panel.has_any_operation() is False


def test_batch_rename_dialog_flags_disk_collisions(tmp_path):
    from gsub.widgets.batch_rename_dialog import BatchRenameDialog

    (tmp_path / "ep01.srt").write_text("existing", encoding="utf-8")
    win = Adw.Window()
    dlg = BatchRenameDialog(win, ["ep01.srt", "ep02.srt"], output_dir=str(tmp_path))
    try:
        assert dlg.get_disk_collisions() == ["ep01.srt"]
        assert dlg.save_button.get_sensitive() is True
        dlg.pattern_row.set_text("{name}_v2")
        assert dlg.get_disk_collisions() == []
    finally:
        win.destroy()


def test_batch_confirm_dialog_shows_clamp_warnings():
    from gsub.widgets.batch_confirm_dialog import BatchConfirmDialog

    win = Adw.Window()
    dlg = BatchConfirmDialog(
        win,
        file_count=2,
        operation_summary=["Time shift: -500ms"],
        selected_count=2,
        format_name="SRT",
        clamped_warnings=[("ep01.srt", 3)],
    )
    try:
        assert dlg.warnings_group is not None
        assert dlg.warnings_group.get_title() == "Timing Clamp Warnings"
    finally:
        win.destroy()


def test_batch_file_row_disables_pango_markup_for_special_chars(capfd):
    from gsub.widgets.batch_file_list import BatchFileItem, BatchFileRow

    path = "/tmp/Tom & Jerry/ep01 <2> & 3.srt"
    item = BatchFileItem(SubtitleDocument(format=SubtitleFormat.SRT), path)
    row = BatchFileRow()
    capfd.readouterr()
    row.bind(item, lambda _it: None)
    err = capfd.readouterr().err

    assert row.get_use_markup() is False
    assert row.get_title() == "ep01 <2> & 3.srt"
    assert row.get_subtitle() == path
    assert "Failed to set text" not in err
    row.unbind()


def test_hidden_ass_tools_do_not_report_active_or_appear_in_summary():
    panel = _make_panel()
    panel.set_style_props_styles([
        ASSStyle(name="Default", fontsize=20),
        ASSStyle(name="Sign", fontsize=30),
    ])

    # Default resolution spin rows initialize to 1920x1080, not 0x0.
    assert int(panel.res_width_row.get_value()) == 1920
    assert int(panel.res_height_row.get_value()) == 1080
    # res_enable_row activates res_enable_switch.
    assert panel.res_enable_row.get_activatable_widget() is panel.res_enable_switch

    # Configure all three ASS-only operations.
    panel.res_enable_switch.set_active(True)
    panel.assign_style_row.set_selected(2)  # Sign
    panel.style_props.fontsize_check.set_active(True)
    panel.style_props.fontsize_row.set_value(28)
    assert panel.has_resolution_change() is True
    assert panel.has_assign_style_change() is True
    assert panel.has_style_props_change() is True
    assert panel.has_any_operation() is True

    # Hiding ASS tools (e.g., after converting batch to SRT) clears/ignores them.
    panel.set_ass_tools_visible(False)
    assert panel.has_resolution_change() is False
    assert panel.has_assign_style_change() is False
    assert panel.get_assign_style() is None
    assert panel.has_style_props_change() is False
    assert panel.has_any_operation() is False
    assert panel.get_summary() == []

    # Non-ASS operations still report normally while ASS tools are hidden.
    panel.offset_row.set_value(500)
    assert panel.has_any_operation() is True
    assert panel.get_summary() == ["Time shift: +500ms"]


def test_modified_icon_is_valid_in_icon_theme():
    from gsub.resources import install_icons
    from gsub.widgets.batch_file_list import BatchFileRow

    install_icons()
    theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
    row = BatchFileRow()
    icon_name = row.modified_icon.get_icon_name()
    assert icon_name == "document-edit-symbolic"
    assert theme.has_icon(icon_name) is True


def test_resolution_rows_are_editable_and_auto_select_on_change():
    panel = _make_panel()
    assert panel.res_enable_switch.get_active() is False
    assert panel.res_width_row.get_sensitive() is True
    assert panel.res_height_row.get_sensitive() is True

    panel.res_width_row.set_value(1280)
    assert panel.res_enable_switch.get_active() is True
    assert panel.has_resolution_change() is True

    # Manual uncheck stays unchecked and height edits re-enable it.
    panel.res_enable_switch.set_active(False)
    assert panel.res_enable_switch.get_active() is False
    panel.res_height_row.set_value(720)
    assert panel.res_enable_switch.get_active() is True

    # Resetting restores 1920x1080 without re-ticking res_enable_switch.
    panel.reset()
    assert int(panel.res_width_row.get_value()) == 1920
    assert int(panel.res_height_row.get_value()) == 1080
    assert panel.res_enable_switch.get_active() is False
    assert panel.has_resolution_change() is False


def test_set_resolution_defaults_does_not_enable_resolution_change():
    panel = _make_panel()
    assert panel.res_enable_switch.get_active() is False

    panel.set_resolution_defaults(1280, 720)
    assert int(panel.res_width_row.get_value()) == 1280
    assert int(panel.res_height_row.get_value()) == 720
    assert panel.res_enable_switch.get_active() is False
    assert panel.has_resolution_change() is False


def test_panel_spin_typing_and_flush_pending_edits():
    panel = _make_panel()
    panel.set_style_props_styles([ASSStyle(name="Default", fontsize=20)])

    panel.offset_row.set_text("500")
    panel.res_width_row.set_text("1280")
    panel.style_props.fontsize_row.set_text("32")
    assert panel.res_enable_switch.get_active() is True
    assert panel.style_props.fontsize_check.get_active() is True

    panel.flush_pending_edits()
    assert int(panel.offset_row.get_value()) == 500
    assert int(panel.res_width_row.get_value()) == 1280
    assert panel.style_props.get_checked_props()["fontsize"] == 32

    # Unchecking resolution after typing must not be re-enabled by flush.
    panel.res_height_row.set_text("720")
    panel.res_enable_switch.set_active(False)
    panel.flush_pending_edits()
    assert panel.res_enable_switch.get_active() is False


def test_batch_file_list_delete_modifier_guards_and_kp_delete():
    file_list = _make_file_list(2)
    file_list._selection.select_item(1, True)
    clear_requests = []
    file_list._request_clear_all = lambda: clear_requests.append(True)

    # Remove button tooltip advertises Delete shortcut.
    assert "(Delete)" in (file_list.remove_button.get_tooltip_text() or "")

    # Alt/Super/Ctrl/Shift variants must be ignored.
    for state in (
        Gdk.ModifierType.ALT_MASK,
        Gdk.ModifierType.SUPER_MASK,
        Gdk.ModifierType.CONTROL_MASK,
        Gdk.ModifierType.SHIFT_MASK,
        Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.ALT_MASK,
    ):
        assert file_list._on_key_pressed(None, Gdk.KEY_Delete, 0, state) is False
    assert file_list.file_count == 2
    assert clear_requests == []

    # Numpad Delete works identically to Delete.
    assert file_list._on_key_pressed(None, Gdk.KEY_KP_Delete, 0, 0) is True
    assert file_list.file_count == 1

    # Ctrl+Shift+KP_Delete requests clear all.
    assert file_list._on_key_pressed(
        None,
        Gdk.KEY_KP_Delete,
        0,
        Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK,
    ) is True
    assert clear_requests == [True]


def test_batch_file_list_clear_all_menu_uses_primary_accel():
    file_list = _make_file_list(1)
    model = file_list.context_popover.get_menu_model()
    accels = {}
    for idx in range(model.get_n_items()):
        action = model.get_item_attribute_value(idx, "action", None)
        accel = model.get_item_attribute_value(idx, "accel", None)
        if action is not None and accel is not None:
            accels[action.get_string()] = accel.get_string()
    assert accels["batch-list.clear-all"] == "<Primary><Shift>Delete"


def test_offset_row_live_typing_updates_operations_without_clobbering():
    panel = _make_panel()
    emitted = []
    panel.connect("operations-changed", lambda *a: emitted.append(panel.get_time_shift_ms()))

    assert panel.get_time_shift_ms() == 0
    assert panel.has_time_shift() is False
    assert panel.has_any_operation() is False

    # Typing a non-zero offset immediately activates time shift without calling update().
    panel.offset_row.set_text("500")
    assert panel.offset_row.get_text() == "500"
    assert panel.get_time_shift_ms() == 500
    assert panel.has_time_shift() is True
    assert panel.has_any_operation() is True
    assert "Time shift: +500ms" in panel.get_summary()
    assert emitted[-1] == 500

    # Typing a partial negative sign must not clobber the entry text.
    panel.offset_row.set_text("-")
    assert panel.offset_row.get_text() == "-"
    assert panel.get_time_shift_ms() == 0
    assert panel.has_time_shift() is False
    assert panel.has_any_operation() is False

    # Completing the negative offset updates live and commits cleanly on flush.
    panel.offset_row.set_text("-250")
    assert panel.offset_row.get_text() == "-250"
    assert panel.get_time_shift_ms() == -250
    assert panel.has_time_shift() is True
    assert "Time shift: -250ms" in panel.get_summary()
    panel.flush_pending_edits()
    assert int(panel.offset_row.get_value()) == -250
    assert panel.get_time_shift_ms() == -250

    # Typing "0" disables time shift immediately.
    panel.offset_row.set_text("0")
    assert panel.get_time_shift_ms() == 0
    assert panel.has_time_shift() is False
    assert panel.has_any_operation() is False

    # Resetting after an uncommitted typed offset clears both value and text.
    panel.flush_pending_edits()
    panel.offset_row.set_text("500")
    assert panel.has_any_operation() is True
    panel.reset()
    assert panel.get_time_shift_ms() == 0
    assert panel.offset_row.get_text() == "0"
    assert panel.has_any_operation() is False
