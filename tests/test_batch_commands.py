"""Snapshot and transaction guarantees for multi-file batch edits."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from gsub.commands.batch_commands import BatchOperationsCommand, prune_batch_history
from gsub.commands.command import CommandManager
from gsub.models import ASSStyle, SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode


def item(start=500, end=2000, fmt=SubtitleFormat.SRT):
    document = SubtitleDocument(
        format=fmt,
        entries=[SubtitleEntry(1, TimeCode.from_milliseconds(start),
                               TimeCode.from_milliseconds(end), "Hello", style="Default")],
        styles=[ASSStyle(name="Default", fontsize=20)] if fmt != SubtitleFormat.SRT else [],
        metadata={"PlayResX": "640", "PlayResY": "480"} if fmt != SubtitleFormat.SRT else {},
    )
    return SimpleNamespace(document=document, modified=False)


def test_batch_shift_undo_restores_clamped_times_across_files():
    items = [item(), item(100, 700)]
    original = [deepcopy(it.document) for it in items]
    references = [it.document for it in items]
    manager = CommandManager()
    command = BatchOperationsCommand(items, offset_ms=-1000)
    assert command.changed_count == 2
    # Preparing a command must not change any live document.
    assert [it.document for it in items] == original
    manager.execute(command)
    shifted = [deepcopy(it.document) for it in items]
    assert items[1].document.entries[0].end_time.total_milliseconds == 0
    assert all(it.modified for it in items)
    manager.undo()
    assert [it.document for it in items] == original
    assert all(it.document is ref for it, ref in zip(items, references))
    assert not any(it.modified for it in items)
    manager.redo()
    assert [it.document for it in items] == shifted


def test_batch_combines_style_resolution_and_timing_in_one_step():
    items = [item(fmt=SubtitleFormat.ASS), item(fmt=SubtitleFormat.ASS)]
    original = [deepcopy(it.document) for it in items]
    command = BatchOperationsCommand(
        items, offset_ms=1000, resolution=(1920, 1080),
        target_styles=["Default"], style_properties={"fontsize": 42, "bold": True})
    manager = CommandManager()
    manager.execute(command)
    for it in items:
        assert it.document.entries[0].start_time.total_milliseconds == 1500
        assert it.document.styles[0].fontsize == 42
        assert it.document.styles[0].bold is True
        assert it.document.metadata["PlayResX"] == "1920"
    manager.undo()
    assert [it.document for it in items] == original
    assert not manager.can_undo()


def test_invalid_batch_preparation_leaves_all_files_untouched():
    items = [item(), item()]
    original = deepcopy(items)
    with pytest.raises(TypeError):
        BatchOperationsCommand(items, offset_ms="invalid")
    assert items == original


@pytest.mark.parametrize("kwargs", [{}, {"offset_ms": 0},
                                  {"resolution": (1920, 1080)},
                                  {"target_styles": ["missing"],
                                   "style_properties": {"fontsize": 30}}])
def test_no_op_batch_does_not_claim_changes(kwargs):
    command = BatchOperationsCommand([item()], **kwargs)
    assert not command.changed
    assert command.changed_count == 0


def test_batch_deduplicates_document_references_and_restores_dirty_state():
    it = item()
    it.document.modified = it.modified = True
    command = BatchOperationsCommand([it, it], offset_ms=100)
    assert command.changed_count == 1
    command.execute()
    assert it.document.entries[0].start_time.total_milliseconds == 600
    command.undo()
    assert it.document.entries[0].start_time.total_milliseconds == 500
    assert it.modified and it.document.modified


def test_redo_uses_prepared_values_after_operation_inputs_change():
    it = item(fmt=SubtitleFormat.ASS)
    props = {"fontsize": 35}
    command = BatchOperationsCommand([it], target_styles=["Default"], style_properties=props)
    command.execute()
    command.undo()
    props["fontsize"] = 99
    command.redo()
    assert it.document.styles[0].fontsize == 35


def test_single_document_time_shift_also_restores_clamped_times():
    from gsub.commands.subtitle_commands import TimeShiftCommand

    it = item(100, 700)
    manager = CommandManager()
    manager.execute(TimeShiftCommand(it.document, -1000))
    assert it.document.entries[0].end_time.total_milliseconds == 0
    manager.undo()
    assert it.document.entries[0].start_time.total_milliseconds == 100
    assert it.document.entries[0].end_time.total_milliseconds == 700
    manager.redo()
    assert it.document.entries[0].end_time.total_milliseconds == 0


def test_batch_assign_style_target_format_clamping_and_history_pruning():
    it1 = item(100, 500, fmt=SubtitleFormat.ASS)
    it2 = item(2000, 4000, fmt=SubtitleFormat.SSA)
    manager = CommandManager()

    cmd1 = BatchOperationsCommand([it1], offset_ms=-300, assign_style="Title")
    assert cmd1.clamped_details() == [(it1, 1)]
    manager.execute(cmd1)
    assert it1.document.entries[0].style == "Title"
    assert it1.document.entries[0].start_time.total_milliseconds == 0

    cmd2 = BatchOperationsCommand([it2], target_format=SubtitleFormat.SRT)
    manager.execute(cmd2)
    assert it2.document.format == SubtitleFormat.SRT

    # Removing it1 prunes only it1's snapshots and preserves it2's undo history!
    prune_batch_history(manager, [it1])
    assert manager.can_undo() is True
    manager.undo()
    assert it2.document.format == SubtitleFormat.SSA
    assert not manager.can_undo()


def test_batch_format_conversion_updates_and_restores_file_paths():
    it_with_path = item(fmt=SubtitleFormat.ASS)
    it_with_path.document.file_path = "/tmp/subs/ep01.ass"
    it_with_path.file_path = "/tmp/subs/ep01.ass"

    it_doc_only = item(fmt=SubtitleFormat.SSA)
    it_doc_only.document.file_path = "/tmp/subs/ep02.ssa"

    manager = CommandManager()
    cmd = BatchOperationsCommand([it_with_path, it_doc_only], target_format=SubtitleFormat.SRT)
    manager.execute(cmd)

    assert it_with_path.document.format == SubtitleFormat.SRT
    assert it_with_path.document.file_path == "/tmp/subs/ep01.srt"
    assert it_with_path.file_path == "/tmp/subs/ep01.srt"
    assert it_doc_only.document.format == SubtitleFormat.SRT
    assert it_doc_only.document.file_path == "/tmp/subs/ep02.srt"
    assert not hasattr(it_doc_only, "file_path")

    manager.undo()
    assert it_with_path.document.format == SubtitleFormat.ASS
    assert it_with_path.document.file_path == "/tmp/subs/ep01.ass"
    assert it_with_path.file_path == "/tmp/subs/ep01.ass"
    assert it_doc_only.document.format == SubtitleFormat.SSA
    assert it_doc_only.document.file_path == "/tmp/subs/ep02.ssa"

    manager.redo()
    assert it_with_path.document.file_path == "/tmp/subs/ep01.srt"
    assert it_with_path.file_path == "/tmp/subs/ep01.srt"
    assert it_doc_only.document.file_path == "/tmp/subs/ep02.srt"


def test_prune_batch_history_handles_nested_batch_operations_in_composite():
    from gsub.commands.command import CompositeCommand

    it1 = item(500, 1000, fmt=SubtitleFormat.SRT)
    it2 = item(500, 1000, fmt=SubtitleFormat.SRT)
    manager = CommandManager()

    batch_both = BatchOperationsCommand([it1, it2], offset_ms=100)
    comp = CompositeCommand([batch_both], "Wrapped batch")
    manager.execute(comp)
    assert it1.document.entries[0].start_time.total_milliseconds == 600
    assert it2.document.entries[0].start_time.total_milliseconds == 600

    # Removing it1 prunes it1 inside the nested BatchOperationsCommand while keeping it2
    prune_batch_history(manager, [it1])
    assert manager.can_undo() is True
    assert not batch_both.references_item(it1)
    assert batch_both.references_item(it2)

    # Removing it2 drops the now-empty composite command completely
    prune_batch_history(manager, [it2])
    assert manager.can_undo() is False


def test_batch_conversion_counts_clamps_on_converted_work_doc():
    # ASS doc has an early Comment (dropped on ASS->SRT) and a later Dialogue (not clamped)
    doc = SubtitleDocument(
        format=SubtitleFormat.ASS,
        entries=[
            SubtitleEntry(
                1,
                TimeCode.from_milliseconds(100),
                TimeCode.from_milliseconds(400),
                "Early comment",
                style="Default",
                is_comment=True,
            ),
            SubtitleEntry(
                2,
                TimeCode.from_milliseconds(5000),
                TimeCode.from_milliseconds(7000),
                "Normal line",
                style="Default",
            ),
        ],
        styles=[ASSStyle(name="Default", fontsize=20)],
    )
    it = SimpleNamespace(document=doc, modified=False)
    cmd = BatchOperationsCommand([it], offset_ms=-500, target_format=SubtitleFormat.SRT)
    assert cmd.clamped_details() == []
    cmd.execute()
    assert len(it.document.entries) == 1
    assert it.document.entries[0].start_time.total_milliseconds == 4500


def test_prune_batch_history_prunes_only_removed_files_from_batch_translate_command():
    from gsub.commands.command import CompositeCommand
    from gsub.commands.translation_commands import BatchTranslateCommand

    it1 = item(500, 1000, fmt=SubtitleFormat.SRT)
    it2 = item(500, 1000, fmt=SubtitleFormat.SRT)
    it1.document.entries[0].text = "Hello one"
    it2.document.entries[0].text = "Hello two"

    manager = CommandManager()
    cmd = BatchTranslateCommand(
        [
            (it1, {0: "Bonjour un"}, []),
            (it2, {0: "Bonjour deux"}, []),
        ]
    )
    manager.execute(cmd)
    assert it1.document.entries[0].text == "Bonjour un"
    assert it2.document.entries[0].text == "Bonjour deux"

    # Removing it1 preserves BatchTranslateCommand undo history for it2.
    prune_batch_history(manager, [it1])
    assert manager.can_undo() is True
    assert not cmd.references_item(it1)
    assert cmd.references_item(it2)

    assert manager.undo() is True
    assert it2.document.entries[0].text == "Hello two"
    # Removed item is untouched by undo.
    assert it1.document.entries[0].text == "Bonjour un"

    # Also verify nested CompositeCommand containing BatchTranslateCommand.
    it3 = item(500, 1000, fmt=SubtitleFormat.SRT)
    it4 = item(500, 1000, fmt=SubtitleFormat.SRT)
    nested = BatchTranslateCommand(
        [(it3, {0: "Hola tres"}, []), (it4, {0: "Hola cuatro"}, [])]
    )
    comp = CompositeCommand([nested], "Nested translate")
    manager.execute(comp)
    prune_batch_history(manager, [it3])
    assert manager.can_undo() is True
    assert not nested.references_item(it3)
    assert nested.references_item(it4)

    prune_batch_history(manager, [it4])
    assert nested.changed_count == 0
