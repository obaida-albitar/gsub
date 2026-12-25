"""Command pattern implementation for undo/redo functionality."""

from .command import Command, CommandManager, CompositeCommand
from .subtitle_commands import (
    AddEntryCommand,
    RemoveEntryCommand,
    EditTextCommand,
    EditTimingCommand,
    DuplicateEntryCommand,
    MoveEntryCommand,
    MoveEntriesCommand,
    TimeShiftCommand,
    EditMarginsCommand,
    EditEntryMetadataCommand,
    SortByTimeCommand,
    BatchTimingFixCommand,
    ScaleTimingCommand,
    TransformTextCommand,
)

from .ass_commands import (
    ReplaceASSHeaderCommand,
)

from .style_commands import (
    EditStyleCommand,
)

from .bulk_style_commands import (
    BulkEditStyleCommand,
    BulkUpdateStylePropsCommand,
)

from .translation_commands import (
    BatchTranslateCommand,
    TranslateEntriesCommand,
)

__all__ = [
    'Command',
    'CommandManager',
    'CompositeCommand',
    'AddEntryCommand',
    'RemoveEntryCommand',
    'EditTextCommand',
    'EditTimingCommand',
    'DuplicateEntryCommand',
    'MoveEntryCommand',
    'MoveEntriesCommand',
    'TimeShiftCommand',

    'ReplaceASSHeaderCommand',

    'EditStyleCommand',
    'BulkEditStyleCommand',
    'BulkUpdateStylePropsCommand',
    'EditMarginsCommand',
    'EditEntryMetadataCommand',
    'SortByTimeCommand',
    'BatchTimingFixCommand',
    'ScaleTimingCommand',
    'TransformTextCommand',
    'TranslateEntriesCommand',
    'BatchTranslateCommand',
]
