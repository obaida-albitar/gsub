"""Atomic subtitle writes and versioned, full-fidelity recovery snapshots.

Recovery uses the model rather than subtitle serialization: serialization can
round ASS timings and omit editor metadata, which must survive a crash.
"""

import codecs
from dataclasses import dataclass, fields
import gc
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import tempfile

from gsub.models import ASSStyle, SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode

_DIGEST_CHUNK_CHARS = 1_048_576
_GC_PAUSE_ENTRY_THRESHOLD = 1000


def _content_digest(content: str) -> bytes:
    """Compute a compact 64-byte BLAKE2b digest without a large UTF-8 spike."""
    if len(content) <= _DIGEST_CHUNK_CHARS:
        return hashlib.blake2b(content.encode("utf-8")).digest()
    hasher = hashlib.blake2b()
    for offset in range(0, len(content), _DIGEST_CHUNK_CHARS):
        hasher.update(content[offset:offset + _DIGEST_CHUNK_CHARS].encode("utf-8"))
    return hasher.digest()


_BOM_BY_ENCODING = {
    "utf-8-sig": codecs.BOM_UTF8,
    "utf8-sig": codecs.BOM_UTF8,
    "utf-16-le": codecs.BOM_UTF16_LE,
    "utf16-le": codecs.BOM_UTF16_LE,
    "utf16le": codecs.BOM_UTF16_LE,
    "utf-16-be": codecs.BOM_UTF16_BE,
    "utf16-be": codecs.BOM_UTF16_BE,
    "utf16be": codecs.BOM_UTF16_BE,
    "utf-32-le": codecs.BOM_UTF32_LE,
    "utf32-le": codecs.BOM_UTF32_LE,
    "utf32le": codecs.BOM_UTF32_LE,
    "utf-32-be": codecs.BOM_UTF32_BE,
    "utf32-be": codecs.BOM_UTF32_BE,
    "utf32be": codecs.BOM_UTF32_BE,
}


def encode_subtitle_bytes(content: str, encoding: str = "utf-8") -> bytes:
    """Encode ``content`` with ``encoding``, ensuring BOMs for UTF-8-SIG/UTF-16/UTF-32."""
    raw_encoding = (encoding or "utf-8").strip()
    norm = raw_encoding.lower().replace("_", "-")
    if norm in ("", "auto", "utf-8", "utf8"):
        return content.encode("utf-8")
    if norm in ("utf-8-sig", "utf8-sig"):
        data = content.encode("utf-8")
        if not data.startswith(codecs.BOM_UTF8):
            data = codecs.BOM_UTF8 + data
        return data
    data = content.encode(raw_encoding)
    bom = _BOM_BY_ENCODING.get(norm)
    if bom is not None and not data.startswith(bom):
        data = bom + data
    return data


def atomic_write_text(path, content: str, encoding: str = "utf-8") -> None:
    """Replace a local file only after a complete encoded write has succeeded.

    Follow symlinks as ordinary ``open(path, 'w')`` does, preserving the link
    itself. Existing permissions are kept; new files are private by default.
    A failed write/replace leaves the original file and no temporary file.
    """
    data = encode_subtitle_bytes(content, encoding)
    target = Path(os.path.realpath(os.fspath(path)))
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        mode = None
    descriptor, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp",
                                              dir=target.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            if mode is not None:
                os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def document_to_dict(document: SubtitleDocument) -> dict:
    """Serialize a SubtitleDocument into a plain JSON-ready dict.

    Builds dicts explicitly instead of calling ``dataclasses.asdict`` (which
    recursively deep-copies every field of every entry and timecode).
    """
    pause_gc = len(document.entries) > _GC_PAUSE_ENTRY_THRESHOLD and gc.isenabled()
    if pause_gc:
        gc.disable()
    try:
        entries = [
            {
                "index": entry.index,
                "start_time": {
                    "hours": (start := entry.start_time).hours,
                    "minutes": start.minutes,
                    "seconds": start.seconds,
                    "milliseconds": start.milliseconds,
                },
                "end_time": {
                    "hours": (end := entry.end_time).hours,
                    "minutes": end.minutes,
                    "seconds": end.seconds,
                    "milliseconds": end.milliseconds,
                },
                "text": entry.text,
                "style": entry.style,
                "margin_l": entry.margin_l,
                "margin_r": entry.margin_r,
                "margin_v": entry.margin_v,
                "layer": entry.layer,
                "actor": entry.actor,
                "effect": entry.effect,
                "is_comment": entry.is_comment,
                "cue_settings": entry.cue_settings,
                "identifier": entry.identifier,
            }
            for entry in document.entries
        ]
        styles = [
            {
                "name": style.name,
                "fontname": style.fontname,
                "fontsize": style.fontsize,
                "primary_color": style.primary_color,
                "secondary_color": style.secondary_color,
                "outline_color": style.outline_color,
                "back_color": style.back_color,
                "bold": style.bold,
                "italic": style.italic,
                "underline": style.underline,
                "strikeout": style.strikeout,
                "scale_x": style.scale_x,
                "scale_y": style.scale_y,
                "spacing": style.spacing,
                "angle": style.angle,
                "border_style": style.border_style,
                "outline": style.outline,
                "shadow": style.shadow,
                "alignment": style.alignment,
                "margin_l": style.margin_l,
                "margin_r": style.margin_r,
                "margin_v": style.margin_v,
                "encoding": style.encoding,
            }
            for style in document.styles
        ]
        return {
            "format": document.format.value,
            "entries": entries,
            "styles": styles,
            "metadata": dict(document.metadata),
            "script_info_order": list(document.script_info_order),
            "script_info_comments": list(document.script_info_comments),
            "aegisub_project_garbage": dict(document.aegisub_project_garbage),
            "modified": document.modified,
            "file_path": document.file_path,
            "extra_sections": {
                k: list(v) for k, v in document.extra_sections.items()
            },
            "encoding": document.encoding,
        }
    finally:
        if pause_gc:
            gc.enable()


def document_from_dict(value: dict) -> SubtitleDocument:
    """Validate recovery input before constructing a document from it."""
    if not isinstance(value, dict):
        raise ValueError("Invalid recovered document")
    value = dict(value)
    try:
        value["format"] = SubtitleFormat(value["format"])
        entries = []
        for raw in value.get("entries", []):
            raw = dict(raw)
            for key in ("start_time", "end_time"):
                time = raw[key]
                if not isinstance(time, dict) or any(type(n) is not int for n in time.values()):
                    raise ValueError("Invalid recovered time")
                raw[key] = TimeCode(**time)
            if not isinstance(raw.get("text"), str) or type(raw.get("index")) is not int:
                raise ValueError("Invalid recovered subtitle")
            for key in ("margin_l", "margin_r", "margin_v", "layer"):
                if key in raw and type(raw[key]) is not int:
                    raise ValueError("Invalid recovered subtitle metadata")
            for key in ("actor", "effect", "cue_settings", "identifier"):
                if key in raw and not isinstance(raw[key], str):
                    raise ValueError("Invalid recovered subtitle metadata")
            if "is_comment" in raw and type(raw["is_comment"]) is not bool:
                raise ValueError("Invalid recovered subtitle metadata")
            if raw.get("style") is not None and not isinstance(raw["style"], str):
                raise ValueError("Invalid recovered subtitle style")
            # SubtitleEntry strips text in __post_init__; restore it exactly.
            entry = SubtitleEntry(**raw)
            entry.text = raw["text"]
            entries.append(entry)
        value["entries"] = entries
        styles = []
        defaults = ASSStyle()
        for raw in value.get("styles", []):
            style = ASSStyle(**raw)
            for item in fields(ASSStyle):
                default, current = getattr(defaults, item.name), getattr(style, item.name)
                if isinstance(default, bool):
                    valid = type(current) is bool
                elif isinstance(default, str):
                    valid = isinstance(current, str)
                else:
                    valid = (type(current) in (int, float) and math.isfinite(current))
                if not valid:
                    raise ValueError("Invalid recovered style property")
            styles.append(style)
        value["styles"] = styles
        allowed = {item.name for item in fields(SubtitleDocument)}
        if set(value) - allowed:
            raise ValueError("Unknown recovered document fields")
        for name in ("metadata", "aegisub_project_garbage"):
            metadata = value.get(name, {})
            if not isinstance(metadata, dict) or any(not isinstance(k, str) or not isinstance(v, str)
                                                     for k, v in metadata.items()):
                raise ValueError("Invalid recovered metadata")
        for name in ("script_info_order", "script_info_comments"):
            if not isinstance(value.get(name, []), list) or any(
                    not isinstance(item, str) for item in value.get(name, [])):
                raise ValueError("Invalid recovered section layout")
        if "extra_sections" in value:
            extra = value["extra_sections"]
            if not isinstance(extra, dict) or any(
                not isinstance(k, str) or not isinstance(v, list)
                or any(not isinstance(line, str) for line in v)
                for k, v in extra.items()
            ):
                raise ValueError("Invalid recovered extra sections")
            value["extra_sections"] = {k: list(v) for k, v in extra.items()}
        if "encoding" in value:
            enc = value["encoding"]
            if not isinstance(enc, str) or not enc.strip():
                raise ValueError("Invalid recovered encoding")
        if value.get("file_path") is not None and not isinstance(value["file_path"], str):
            raise ValueError("Invalid recovered file path")
        document = SubtitleDocument(**value)
        document.modified = True
        return document
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("Invalid recovered document") from error


@dataclass
class RecoveredBatch:
    document: SubtitleDocument
    file_path: str
    selected: bool = True
    saved_content: str | None = None


@dataclass
class RecoverySession:
    editor: SubtitleDocument | None
    batch: list[RecoveredBatch]


class RecoveryStore:
    """One atomic snapshot of the dirty documents in an application window."""

    def __init__(self, directory, filename="recovery.json"):
        self.path = Path(directory) / filename
        self._last_digest = None
        self._last_revision = None

    def save(self, editor=None, batch=(), *, revision=None):
        batch = list(batch)
        if editor is None and not batch:
            self.clear()
            return
        if (revision is not None
                and revision == self._last_revision
                and self.path.exists()):
            return
        try:
            value = {
                "version": 1,
                "editor": document_to_dict(editor) if editor is not None else None,
                "batch": [{"document": document_to_dict(item.document),
                           "file_path": item.file_path, "selected": item.selected,
                           "saved_content": item.saved_content} for item in batch],
            }
            content = json.dumps(value, ensure_ascii=False, allow_nan=False,
                                 separators=(",", ":"))
            del value
            digest = _content_digest(content)
            if digest == self._last_digest and self.path.exists():
                self._last_revision = revision
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self.path, content)
        except Exception:
            self._last_revision = None
            raise
        self._last_digest = digest
        self._last_revision = revision

    def load(self):
        if not self.path.exists():
            return None
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or value.get("version") != 1:
                raise ValueError("Unsupported recovery format")
            editor = (document_from_dict(value["editor"])
                      if value.get("editor") is not None else None)
            batch = []
            for raw in value.get("batch", []):
                if not isinstance(raw.get("file_path"), str) or not raw["file_path"]:
                    raise ValueError("Invalid recovered batch path")
                if type(raw.get("selected", True)) is not bool:
                    raise ValueError("Invalid recovered batch selection")
                if raw.get("saved_content") is not None and not isinstance(raw["saved_content"], str):
                    raise ValueError("Invalid saved batch content")
                batch.append(RecoveredBatch(document_from_dict(raw["document"]),
                                            raw["file_path"], raw.get("selected", True),
                                            raw.get("saved_content")))
            return RecoverySession(editor, batch) if editor is not None or batch else None
        except (TypeError, KeyError, AttributeError) as error:
            raise ValueError("Invalid recovery snapshot") from error

    def clear(self):
        self.path.unlink(missing_ok=True)
        self._last_digest = None
        self._last_revision = None
