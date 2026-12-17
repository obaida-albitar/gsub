"""Unit tests for command pattern and subtitle commands."""

import pytest
from gsub.commands import (
    CommandManager, AddEntryCommand, RemoveEntryCommand, EditTextCommand,
    EditTimingCommand, DuplicateEntryCommand, MoveEntryCommand, MoveEntriesCommand,
    TimeShiftCommand, EditEntryMetadataCommand, ScaleTimingCommand,
    BatchTimingFixCommand, TransformTextCommand,
)
from gsub.models import TimeCode, SubtitleDocument, SubtitleEntry, SubtitleFormat


class TestCommandManager:
    """Tests for CommandManager."""

    @pytest.mark.unit
    @pytest.mark.command
    def test_command_manager_initialization(self):
        """Test CommandManager initialization."""
        cm = CommandManager()
        assert cm.can_undo() is False
        assert cm.can_redo() is False

    @pytest.mark.unit
    @pytest.mark.command
    def test_command_manager_max_history(self):
        """Test CommandManager respects max history."""
        cm = CommandManager(max_history=5)
        assert cm._max_history == 5

    @pytest.mark.unit
    @pytest.mark.command
    def test_execute_command(self, sample_srt_document, sample_entry):
        """Test executing a command."""
        cm = CommandManager()
        cmd = AddEntryCommand(sample_srt_document, sample_entry)
        
        initial_count = len(sample_srt_document.entries)
        cm.execute(cmd)
        
        assert len(sample_srt_document.entries) == initial_count + 1
        assert cm.can_undo() is True
        assert cm.can_redo() is False

    @pytest.mark.unit
    @pytest.mark.command
    def test_undo_command(self, sample_srt_document, sample_entry):
        """Test undoing a command."""
        cm = CommandManager()
        cmd = AddEntryCommand(sample_srt_document, sample_entry)
        
        initial_count = len(sample_srt_document.entries)
        cm.execute(cmd)
        cm.undo()
        
        assert len(sample_srt_document.entries) == initial_count
        assert cm.can_undo() is False
        assert cm.can_redo() is True

    @pytest.mark.unit
    @pytest.mark.command
    def test_redo_command(self, sample_srt_document, sample_entry):
        """Test redoing a command."""
        cm = CommandManager()
        cmd = AddEntryCommand(sample_srt_document, sample_entry)
        
        initial_count = len(sample_srt_document.entries)
        cm.execute(cmd)
        cm.undo()
        cm.redo()
        
        assert len(sample_srt_document.entries) == initial_count + 1
        assert cm.can_undo() is True
        assert cm.can_redo() is False

    @pytest.mark.unit
    @pytest.mark.command
    def test_execute_clears_redo_stack(self, sample_srt_document):
        """Test that executing a new command clears redo stack."""
        cm = CommandManager()
        entry1 = SubtitleEntry(1, TimeCode(), TimeCode(), "Entry 1")
        entry2 = SubtitleEntry(2, TimeCode(), TimeCode(), "Entry 2")
        
        cm.execute(AddEntryCommand(sample_srt_document, entry1))
        cm.undo()
        assert cm.can_redo() is True
        
        cm.execute(AddEntryCommand(sample_srt_document, entry2))
        assert cm.can_redo() is False

    @pytest.mark.unit
    @pytest.mark.command
    def test_max_history_limit(self, sample_srt_document):
        """Test that history is limited to max_history."""
        cm = CommandManager(max_history=3)
        
        for i in range(5):
            entry = SubtitleEntry(i, TimeCode(), TimeCode(), f"Entry {i}")
            cm.execute(AddEntryCommand(sample_srt_document, entry))
        
        # Should only be able to undo 3 times
        undo_count = 0
        while cm.can_undo():
            cm.undo()
            undo_count += 1
        
        assert undo_count == 3

    @pytest.mark.unit
    @pytest.mark.command
    def test_clear_history(self, sample_srt_document, sample_entry):
        """Test clearing command history."""
        cm = CommandManager()
        cm.execute(AddEntryCommand(sample_srt_document, sample_entry))
        cm.undo()
        
        cm.clear()
        
        assert cm.can_undo() is False
        assert cm.can_redo() is False

    @pytest.mark.unit
    @pytest.mark.command
    def test_get_undo_description(self, sample_srt_document, sample_entry):
        """Test getting undo command description."""
        cm = CommandManager()
        cm.execute(AddEntryCommand(sample_srt_document, sample_entry))
        
        description = cm.get_undo_description()
        assert "Add subtitle" in description

    @pytest.mark.unit
    @pytest.mark.command
    def test_get_redo_description(self, sample_srt_document, sample_entry):
        """Test getting redo command description."""
        cm = CommandManager()
        cm.execute(AddEntryCommand(sample_srt_document, sample_entry))
        cm.undo()
        
        description = cm.get_redo_description()
        assert "Add subtitle" in description

    @pytest.mark.unit
    @pytest.mark.command
    def test_undo_description_tracks_next_command(self, sample_srt_document):
        """The description names the command that WILL be undone next.

        This is the contract the undo/redo toasts in the main window rely
        on: the description must be captured before calling undo().
        """
        cm = CommandManager()
        entry = SubtitleEntry(1, TimeCode(), TimeCode(), "Entry 1")
        cm.execute(AddEntryCommand(sample_srt_document, entry))
        cm.execute(RemoveEntryCommand(sample_srt_document, 0))

        first = cm.get_undo_description()
        assert "Remove" in first

        assert cm.undo() is True
        # After undoing, the description names the next command to undo...
        second = cm.get_undo_description()
        assert second != first
        assert "Add subtitle" in second
        # ...and the undone command is now the next redo.
        assert cm.get_redo_description() == first


class TestAddEntryCommand:
    """Tests for AddEntryCommand."""

    @pytest.mark.unit
    @pytest.mark.command
    def test_add_entry_at_end(self, sample_srt_document):
        """Test adding entry at end of document."""
        entry = SubtitleEntry(99, TimeCode(0, 0, 10, 0), TimeCode(0, 0, 11, 0), "New entry")
        cmd = AddEntryCommand(sample_srt_document, entry)
        
        initial_count = len(sample_srt_document.entries)
        cmd.execute()
        
        assert len(sample_srt_document.entries) == initial_count + 1
        assert sample_srt_document.entries[-1].text == "New entry"

    @pytest.mark.unit
    @pytest.mark.command
    def test_add_entry_at_position(self, sample_srt_document):
        """Test adding entry at specific position."""
        entry = SubtitleEntry(99, TimeCode(), TimeCode(), "Inserted entry")
        cmd = AddEntryCommand(sample_srt_document, entry, position=1)
        
        cmd.execute()
        
        assert sample_srt_document.entries[1].text == "Inserted entry"

    @pytest.mark.unit
    @pytest.mark.command
    def test_add_entry_undo(self, sample_srt_document):
        """Test undoing add entry."""
        entry = SubtitleEntry(99, TimeCode(), TimeCode(), "New entry")
        cmd = AddEntryCommand(sample_srt_document, entry)
        
        initial_count = len(sample_srt_document.entries)
        cmd.execute()
        cmd.undo()
        
        assert len(sample_srt_document.entries) == initial_count

    @pytest.mark.unit
    @pytest.mark.command
    def test_add_entry_reindex(self, sample_srt_document):
        """Test that adding entry triggers reindexing."""
        entry = SubtitleEntry(99, TimeCode(), TimeCode(), "New entry")
        cmd = AddEntryCommand(sample_srt_document, entry)
        
        cmd.execute()
        
        # Check all entries are properly indexed
        for i, e in enumerate(sample_srt_document.entries, start=1):
            assert e.index == i


class TestRemoveEntryCommand:
    """Tests for RemoveEntryCommand."""

    @pytest.mark.unit
    @pytest.mark.command
    def test_remove_entry(self, sample_srt_document):
        """Test removing an entry."""
        cmd = RemoveEntryCommand(sample_srt_document, 1)
        
        initial_count = len(sample_srt_document.entries)
        removed_text = sample_srt_document.entries[1].text
        cmd.execute()
        
        assert len(sample_srt_document.entries) == initial_count - 1
        assert all(e.text != removed_text for e in sample_srt_document.entries)

    @pytest.mark.unit
    @pytest.mark.command
    def test_remove_entry_undo(self, sample_srt_document):
        """Test undoing remove entry."""
        cmd = RemoveEntryCommand(sample_srt_document, 1)
        
        initial_count = len(sample_srt_document.entries)
        removed_text = sample_srt_document.entries[1].text
        cmd.execute()
        cmd.undo()
        
        assert len(sample_srt_document.entries) == initial_count
        assert sample_srt_document.entries[1].text == removed_text

    @pytest.mark.unit
    @pytest.mark.command
    def test_remove_entry_invalid_position(self, sample_srt_document):
        """Test removing entry at invalid position."""
        cmd = RemoveEntryCommand(sample_srt_document, 999)
        
        initial_count = len(sample_srt_document.entries)
        cmd.execute()
        
        assert len(sample_srt_document.entries) == initial_count


class TestEditTextCommand:
    """Tests for EditTextCommand."""

    @pytest.mark.unit
    @pytest.mark.command
    def test_edit_text(self, sample_srt_document):
        """Test editing subtitle text."""
        cmd = EditTextCommand(sample_srt_document, 0, "Modified text")
        
        cmd.execute()
        
        assert sample_srt_document.entries[0].text == "Modified text"

    @pytest.mark.unit
    @pytest.mark.command
    def test_edit_text_undo(self, sample_srt_document):
        """Test undoing text edit."""
        original_text = sample_srt_document.entries[0].text
        cmd = EditTextCommand(sample_srt_document, 0, "Modified text")
        
        cmd.execute()
        cmd.undo()
        
        assert sample_srt_document.entries[0].text == original_text

    @pytest.mark.unit
    @pytest.mark.command
    def test_edit_text_marks_modified(self, sample_srt_document):
        """Test that editing text marks document as modified."""
        sample_srt_document.modified = False
        cmd = EditTextCommand(sample_srt_document, 0, "Modified text")
        
        cmd.execute()
        
        assert sample_srt_document.modified is True


class TestEditTimingCommand:
    """Tests for EditTimingCommand."""

    @pytest.mark.unit
    @pytest.mark.command
    def test_edit_start_time(self, sample_srt_document):
        """Test editing start time."""
        new_start = TimeCode(0, 0, 5, 0)
        cmd = EditTimingCommand(sample_srt_document, 0, new_start=new_start)
        
        cmd.execute()
        
        assert sample_srt_document.entries[0].start_time.total_milliseconds == 5000

    @pytest.mark.unit
    @pytest.mark.command
    def test_edit_end_time(self, sample_srt_document):
        """Test editing end time."""
        new_end = TimeCode(0, 0, 10, 0)
        cmd = EditTimingCommand(sample_srt_document, 0, new_end=new_end)
        
        cmd.execute()
        
        assert sample_srt_document.entries[0].end_time.total_milliseconds == 10000

    @pytest.mark.unit
    @pytest.mark.command
    def test_edit_both_times(self, sample_srt_document):
        """Test editing both start and end times."""
        new_start = TimeCode(0, 0, 5, 0)
        new_end = TimeCode(0, 0, 10, 0)
        cmd = EditTimingCommand(sample_srt_document, 0, new_start=new_start, new_end=new_end)
        
        cmd.execute()
        
        assert sample_srt_document.entries[0].start_time.total_milliseconds == 5000
        assert sample_srt_document.entries[0].end_time.total_milliseconds == 10000

    @pytest.mark.unit
    @pytest.mark.command
    def test_edit_timing_undo(self, sample_srt_document):
        """Test undoing timing edit."""
        original_start = sample_srt_document.entries[0].start_time.total_milliseconds
        new_start = TimeCode(0, 0, 5, 0)
        cmd = EditTimingCommand(sample_srt_document, 0, new_start=new_start)
        
        cmd.execute()
        cmd.undo()
        
        assert sample_srt_document.entries[0].start_time.total_milliseconds == original_start


class TestDuplicateEntryCommand:
    """Tests for DuplicateEntryCommand."""

    @pytest.mark.unit
    @pytest.mark.command
    def test_duplicate_entry(self, sample_srt_document):
        """Test duplicating an entry."""
        cmd = DuplicateEntryCommand(sample_srt_document, 0)
        
        initial_count = len(sample_srt_document.entries)
        original_text = sample_srt_document.entries[0].text
        cmd.execute()
        
        assert len(sample_srt_document.entries) == initial_count + 1
        assert sample_srt_document.entries[1].text == original_text

    @pytest.mark.unit
    @pytest.mark.command
    def test_duplicate_entry_timing(self, sample_srt_document):
        """Test that duplicated entry has adjusted timing."""
        original_end = sample_srt_document.entries[0].end_time.total_milliseconds
        cmd = DuplicateEntryCommand(sample_srt_document, 0)
        
        cmd.execute()
        
        # Duplicate should start after original ends
        duplicate_start = sample_srt_document.entries[1].start_time.total_milliseconds
        assert duplicate_start > original_end

    @pytest.mark.unit
    @pytest.mark.command
    def test_duplicate_entry_undo(self, sample_srt_document):
        """Test undoing duplicate entry."""
        cmd = DuplicateEntryCommand(sample_srt_document, 0)
        
        initial_count = len(sample_srt_document.entries)
        cmd.execute()
        cmd.undo()
        
        assert len(sample_srt_document.entries) == initial_count

    @pytest.mark.unit
    @pytest.mark.command
    def test_duplicate_inverted_cue_clamps_duration_without_negative_timecode(self):
        doc = SubtitleDocument(
            format=SubtitleFormat.SRT,
            entries=[
                SubtitleEntry(
                    1,
                    TimeCode(0, 0, 5, 0),
                    TimeCode(0, 0, 1, 0),
                    "Inverted",
                ),
            ],
        )
        cmd = DuplicateEntryCommand(doc, 0)
        cmd.execute()
        dup = doc.entries[1]
        assert dup.start_time.hours >= 0
        assert dup.end_time.hours >= 0
        assert dup.start_time.total_milliseconds == 1100
        assert dup.end_time.total_milliseconds == 1100
        assert not str(dup.end_time).startswith("-")


class TestMoveEntryCommand:
    """Tests for MoveEntryCommand."""

    @pytest.mark.unit
    @pytest.mark.command
    def test_move_entry(self, sample_srt_document):
        """Test moving an entry."""
        text_at_0 = sample_srt_document.entries[0].text
        cmd = MoveEntryCommand(sample_srt_document, 0, 2)
        
        cmd.execute()
        
        assert sample_srt_document.entries[2].text == text_at_0

    @pytest.mark.unit
    @pytest.mark.command
    def test_move_entry_undo(self, sample_srt_document):
        """Test undoing move entry."""
        text_at_0 = sample_srt_document.entries[0].text
        cmd = MoveEntryCommand(sample_srt_document, 0, 2)
        
        cmd.execute()
        cmd.undo()
        
        assert sample_srt_document.entries[0].text == text_at_0


class TestTimeShiftCommand:
    """Tests for TimeShiftCommand."""

    @pytest.mark.unit
    @pytest.mark.command
    def test_time_shift_all_entries(self, sample_srt_document):
        """Test shifting time for all entries."""
        original_times = [(e.start_time.total_milliseconds, e.end_time.total_milliseconds) 
                          for e in sample_srt_document.entries]
        cmd = TimeShiftCommand(sample_srt_document, 1000)
        
        cmd.execute()
        
        for i, entry in enumerate(sample_srt_document.entries):
            assert entry.start_time.total_milliseconds == original_times[i][0] + 1000
            assert entry.end_time.total_milliseconds == original_times[i][1] + 1000

    @pytest.mark.unit
    @pytest.mark.command
    def test_time_shift_selected_entries(self, sample_srt_document):
        """Test shifting time for selected entries only."""
        original_start = sample_srt_document.entries[1].start_time.total_milliseconds
        cmd = TimeShiftCommand(sample_srt_document, 1000, positions=[1])
        
        cmd.execute()
        
        assert sample_srt_document.entries[1].start_time.total_milliseconds == original_start + 1000

    @pytest.mark.unit
    @pytest.mark.command
    def test_time_shift_negative(self, sample_srt_document):
        """Test shifting time backward."""
        original_start = sample_srt_document.entries[0].start_time.total_milliseconds
        cmd = TimeShiftCommand(sample_srt_document, -100)
        
        cmd.execute()
        
        expected = max(0, original_start - 100)
        assert sample_srt_document.entries[0].start_time.total_milliseconds == expected

    @pytest.mark.unit
    @pytest.mark.command
    def test_time_shift_undo(self, sample_srt_document):
        """Test undoing time shift."""
        original_times = [(e.start_time.total_milliseconds, e.end_time.total_milliseconds) 
                          for e in sample_srt_document.entries]
        cmd = TimeShiftCommand(sample_srt_document, 1000)
        
        cmd.execute()
        cmd.undo()
        
        for i, entry in enumerate(sample_srt_document.entries):
            assert entry.start_time.total_milliseconds == original_times[i][0]
            assert entry.end_time.total_milliseconds == original_times[i][1]

    @pytest.mark.unit
    @pytest.mark.command
    def test_time_shift_empty_positions_shifts_zero_entries(self, sample_srt_document):
        original_times = [
            (e.start_time.total_milliseconds, e.end_time.total_milliseconds)
            for e in sample_srt_document.entries
        ]
        sample_srt_document.modified = False
        cmd = TimeShiftCommand(sample_srt_document, 1000, positions=[])
        cmd.execute()
        assert not sample_srt_document.modified
        assert [
            (e.start_time.total_milliseconds, e.end_time.total_milliseconds)
            for e in sample_srt_document.entries
        ] == original_times

    @pytest.mark.unit
    @pytest.mark.command
    def test_time_shift_start_only_and_end_only(self, sample_srt_document):
        start0 = sample_srt_document.entries[0].start_time.total_milliseconds
        end0 = sample_srt_document.entries[0].end_time.total_milliseconds
        cmd_s = TimeShiftCommand(sample_srt_document, 200, positions=[0], target="start")
        cmd_s.execute()
        assert sample_srt_document.entries[0].start_time.total_milliseconds == start0 + 200
        assert sample_srt_document.entries[0].end_time.total_milliseconds == end0
        cmd_s.undo()

        cmd_e = TimeShiftCommand(sample_srt_document, 300, positions=[0], target="end")
        cmd_e.execute()
        assert sample_srt_document.entries[0].start_time.total_milliseconds == start0
        assert sample_srt_document.entries[0].end_time.total_milliseconds == end0 + 300


class TestNewV09Commands:
    @pytest.mark.unit
    @pytest.mark.command
    def test_duplicate_copies_all_ass_fields(self):
        doc = SubtitleDocument(format=SubtitleFormat.ASS, entries=[
            SubtitleEntry(
                1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 2, 0), "Text",
                style="Sign", margin_l=10, margin_r=20, margin_v=30,
                layer=5, actor="Alice", effect="Banner", is_comment=True,
            ),
        ])
        DuplicateEntryCommand(doc, 0).execute()
        dup = doc.entries[1]
        assert (dup.style, dup.margin_l, dup.margin_r, dup.margin_v) == ("Sign", 10, 20, 30)
        assert (dup.layer, dup.actor, dup.effect, dup.is_comment) == (5, "Alice", "Banner", True)

    @pytest.mark.unit
    @pytest.mark.command
    def test_edit_entry_metadata_command_undo_redo(self):
        doc = SubtitleDocument(format=SubtitleFormat.ASS, entries=[
            SubtitleEntry(1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 2, 0), "Text", layer=1, actor="A", effect="E"),
        ])
        cm = CommandManager()
        cm.execute(EditEntryMetadataCommand(doc, 0, layer=3, actor="B", effect="F"))
        assert (doc.entries[0].layer, doc.entries[0].actor, doc.entries[0].effect) == (3, "B", "F")
        cm.undo()
        assert (doc.entries[0].layer, doc.entries[0].actor, doc.entries[0].effect) == (1, "A", "E")
        cm.redo()
        assert (doc.entries[0].layer, doc.entries[0].actor, doc.entries[0].effect) == (3, "B", "F")

    @pytest.mark.unit
    @pytest.mark.command
    def test_coalesced_edit_text_merges_and_resets(self, sample_srt_document):
        cm = CommandManager()
        orig = sample_srt_document.entries[0].text
        cm.execute_coalesced(EditTextCommand(sample_srt_document, 0, "A"), merge_window_ms=5000)
        cm.execute_coalesced(EditTextCommand(sample_srt_document, 0, "AB"), merge_window_ms=5000)
        cm.execute_coalesced(EditTextCommand(sample_srt_document, 0, "ABC"), merge_window_ms=5000)
        assert sample_srt_document.entries[0].text == "ABC"
        cm.undo()
        assert sample_srt_document.entries[0].text == orig
        assert not cm.can_undo()
        cm.redo()
        assert sample_srt_document.entries[0].text == "ABC"

        # Different position or reset_coalesce creates a new undo step
        cm.reset_coalesce()
        cm.execute_coalesced(EditTextCommand(sample_srt_document, 0, "ABCD"), merge_window_ms=5000)
        cm.undo()
        assert sample_srt_document.entries[0].text == "ABC"

    @pytest.mark.unit
    @pytest.mark.command
    def test_scale_timing_transform_text_and_move_entries(self):
        doc = SubtitleDocument(format=SubtitleFormat.ASS, entries=[
            SubtitleEntry(1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 2, 0), "{\\i1}hello"),
            SubtitleEntry(2, TimeCode(0, 0, 3, 0), TimeCode(0, 0, 4, 0), "[SFX] BOB: world"),
            SubtitleEntry(3, TimeCode(0, 0, 5, 0), TimeCode(0, 0, 6, 0), "third"),
        ])
        cm = CommandManager()
        cm.execute(ScaleTimingCommand(doc, 2.0, pivot_ms=0))
        assert doc.entries[0].start_time.total_milliseconds == 2000
        assert doc.entries[0].end_time.total_milliseconds == 4000
        cm.undo()
        assert doc.entries[0].start_time.total_milliseconds == 1000

        cm.execute(TransformTextCommand(doc, [0], "upper"))
        assert doc.entries[0].text == "{\\i1}HELLO"
        cm.execute(TransformTextCommand(doc, [1], "strip_sdh"))
        assert doc.entries[1].text == "world"

        move_cmd = MoveEntriesCommand(doc, [1, 2], -1)
        assert move_cmd.changed and move_cmd.new_positions == [0, 1]
        cm.execute(move_cmd)
        assert [e.text for e in doc.entries] == ["world", "third", "{\\i1}HELLO"]
        cm.undo()
        assert [e.text for e in doc.entries] == ["{\\i1}HELLO", "world", "third"]

        fix_cmd = BatchTimingFixCommand(doc, [(0, 500), (3000, 4000), (5000, 6000)], "Fix")
        cm.execute(fix_cmd)
        assert doc.entries[0].end_time.total_milliseconds == 500
        cm.undo()
        assert doc.entries[0].end_time.total_milliseconds == 2000
