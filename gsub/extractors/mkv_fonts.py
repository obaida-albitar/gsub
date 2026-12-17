"""Extract embedded font attachments from Matroska (MKV) containers.

Used to feed attached fonts into libmpv/libass (via ``sub_fonts_dir``) so
embedded ASS/SSA subtitle tracks render with their bundled typography.
"""

from __future__ import annotations

import os
import posixpath
import shutil
import tempfile
from typing import Optional

try:
    import av
except ImportError:  # pragma: no cover - optional when PyAV absent
    av = None

from gsub.logger import get_logger

logger = get_logger(__name__)

FONT_EXTENSIONS = (".ttf", ".otf", ".ttc", ".woff", ".woff2")
FONT_MIMETYPE_KEYWORDS = (
    "font/",
    "truetype",
    "opentype",
    "sfnt",
    "x-font",
)


def _stream_metadata(stream) -> dict:
    meta = getattr(stream, "metadata", None)
    return meta if isinstance(meta, dict) else {}


def _stream_filename(stream) -> str:
    meta = _stream_metadata(stream)
    name = (
        getattr(stream, "name", None)
        or meta.get("filename")
        or meta.get("FILENAME")
        or ""
    )
    return str(name)


def _stream_mimetype(stream) -> str:
    meta = _stream_metadata(stream)
    mime = (
        getattr(stream, "mimetype", None)
        or meta.get("mimetype")
        or meta.get("MIMETYPE")
        or ""
    )
    return str(mime)


def _stream_payload(stream) -> bytes:
    data = getattr(stream, "data", None)
    if data is None:
        cc = getattr(stream, "codec_context", None)
        data = getattr(cc, "extradata", None) if cc is not None else None
    if not data:
        return b""
    return bytes(data)


def _is_font_attachment(stream) -> bool:
    if getattr(stream, "type", None) != "attachment":
        return False
    mime = _stream_mimetype(stream).lower()
    if any(kw in mime for kw in FONT_MIMETYPE_KEYWORDS):
        return True
    name = _stream_filename(stream).lower().strip()
    return name.endswith(FONT_EXTENSIONS)


def _default_extension_for_mime(mime: str) -> str:
    m = mime.lower()
    if "opentype" in m:
        return ".otf"
    if "woff2" in m:
        return ".woff2"
    if "woff" in m:
        return ".woff"
    return ".ttf"


def _sanitize_filename(raw_name: str, index: int, mime: str = "") -> str:
    cleaned = (raw_name or "").replace("\x00", "").replace("\\", "/")
    base = posixpath.basename(cleaned).strip()
    if base in ("", ".", "..") or base.startswith("."):
        ext = _default_extension_for_mime(mime)
        return f"font_{index}{ext}"
    return base


def extract_mkv_fonts(
    video_path: str, dest_dir: Optional[str] = None
) -> tuple[Optional[str], list[str]]:
    """Extract font attachments from *video_path* into a directory.

    Returns ``(font_dir, extracted_paths)`` if at least one font attachment was
    written, or ``(None, [])`` when no fonts exist, PyAV is unavailable, or
    reading fails. When *dest_dir* is ``None``, a temporary directory is created
    on demand (and removed if extraction fails or yields no fonts).
    """
    if av is None or not video_path:
        return (None, [])

    created_temp = False
    target_dir: Optional[str] = dest_dir
    extracted: list[str] = []
    container = None

    try:
        container = av.open(video_path)
        for idx, stream in enumerate(getattr(container, "streams", ())):
            try:
                if not _is_font_attachment(stream):
                    continue
                payload = _stream_payload(stream)
                if not payload:
                    continue

                if target_dir is None:
                    target_dir = tempfile.mkdtemp(prefix="gsub_fonts_")
                    created_temp = True
                else:
                    os.makedirs(target_dir, exist_ok=True)

                filename = _sanitize_filename(
                    _stream_filename(stream), idx, _stream_mimetype(stream)
                )
                out_path = os.path.join(target_dir, filename)
                if os.path.exists(out_path):
                    stem, ext = os.path.splitext(filename)
                    suffix = idx
                    out_path = os.path.join(target_dir, f"{stem}_{suffix}{ext}")
                    while os.path.exists(out_path):
                        suffix += 1
                        out_path = os.path.join(target_dir, f"{stem}_{suffix}{ext}")

                real_dir = os.path.realpath(target_dir)
                real_out = os.path.realpath(out_path)
                if os.path.dirname(real_out) != real_dir:
                    continue

                with open(out_path, "wb") as fh:
                    fh.write(payload)
                extracted.append(out_path)
            except Exception as exc:
                logger.debug(
                    f"Skipping MKV font attachment #{idx} from {video_path}: {exc}"
                )
                continue
    except Exception as exc:
        logger.debug(f"Could not extract MKV font attachments from {video_path}: {exc}")
        if not extracted and created_temp and target_dir:
            cleanup_font_dir(target_dir)
        if not extracted:
            return (None, [])
    finally:
        if container is not None:
            try:
                container.close()
            except Exception:
                pass

    if not extracted:
        if created_temp and target_dir:
            cleanup_font_dir(target_dir)
        return (None, [])
    return (target_dir, extracted)


def cleanup_font_dir(font_dir: Optional[str]) -> None:
    """Remove an extracted font directory (best effort)."""
    if not font_dir:
        return
    try:
        shutil.rmtree(font_dir, ignore_errors=True)
    except Exception:
        pass
