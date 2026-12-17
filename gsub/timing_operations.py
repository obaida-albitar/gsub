"""Pure, GTK-free timing transformations for subtitle cues."""

from __future__ import annotations

import math
from typing import Iterable, Optional

from gsub.models import SubtitleFormat


def step_ms_for_format(fmt: SubtitleFormat) -> int:
    """Return the timing quantization step in milliseconds for ``fmt``."""
    return 10 if fmt in (SubtitleFormat.ASS, SubtitleFormat.SSA) else 1


def quantize_ms(ms: float, step_ms: int = 1) -> int:
    """Round ``ms`` to the nearest non-negative multiple of ``step_ms``."""
    val = int(round(ms))
    if step_ms > 1:
        val = int(round(val / step_ms)) * step_ms
    return max(0, val)


def _floor_ms(ms: int, step_ms: int = 1) -> int:
    """Floor ``ms`` to a non-negative multiple of ``step_ms``."""
    if ms <= 0:
        return 0
    if step_ms > 1:
        return (int(ms) // step_ms) * step_ms
    return int(ms)


def _ceil_ms(ms: int, step_ms: int = 1) -> int:
    """Ceil ``ms`` to a non-negative multiple of ``step_ms``."""
    if ms <= 0:
        return 0
    if step_ms > 1:
        return ((int(ms) + step_ms - 1) // step_ms) * step_ms
    return int(ms)


def fps_scale_factor(source_fps: float, target_fps: float) -> float:
    """Compute the linear time-scale factor for converting between framerates."""
    if (
        isinstance(source_fps, bool)
        or isinstance(target_fps, bool)
        or not math.isfinite(source_fps)
        or not math.isfinite(target_fps)
        or source_fps <= 0
        or target_fps <= 0
    ):
        raise ValueError("Source and target framerates must be positive finite numbers.")
    return float(source_fps) / float(target_fps)


def scale_times(
    entries,
    factor: float,
    pivot_ms: int = 0,
    step_ms: int = 1,
    positions: Optional[Iterable[int]] = None,
) -> list[tuple[int, int]]:
    """Scale cue timings around ``pivot_ms`` by ``factor``.

    Returns a list of ``(start_ms, end_ms)`` pairs aligned 1-to-1 with
    ``entries`` without mutating ``entries``.
    """
    if isinstance(factor, bool) or not math.isfinite(factor) or factor <= 0:
        raise ValueError("Scale factor must be a positive finite number.")
    if isinstance(pivot_ms, bool) or not math.isfinite(pivot_ms) or pivot_ms < 0:
        raise ValueError("Pivot time must be a non-negative finite number.")

    selected = set(range(len(entries))) if positions is None else set(positions)
    min_dur = max(1, step_ms)
    result: list[tuple[int, int]] = []
    for idx, entry in enumerate(entries):
        s0 = entry.start_time.total_milliseconds
        e0 = entry.end_time.total_milliseconds
        if idx not in selected:
            result.append((s0, e0))
            continue
        new_s = quantize_ms(pivot_ms + (s0 - pivot_ms) * factor, step_ms)
        new_e = quantize_ms(pivot_ms + (e0 - pivot_ms) * factor, step_ms)
        if e0 > s0 and new_e <= new_s:
            new_e = new_s + min_dur
        result.append((new_s, new_e))
    return result


def _group_indices(entries, same_style_layer_only: bool, is_ass: bool) -> dict:
    groups: dict = {}
    for idx, entry in enumerate(entries):
        if getattr(entry, "is_comment", False):
            continue
        key = ((entry.style or "Default"), entry.layer) if (same_style_layer_only and is_ass) else None
        groups.setdefault(key, []).append(idx)
    return groups


def resolve_overlaps(
    entries,
    min_gap_ms: int = 0,
    step_ms: int = 1,
    same_style_layer_only: bool = True,
    is_ass: bool = False,
) -> list[tuple[int, int]]:
    """Eliminate overlaps between sequential cues while keeping positive durations."""
    if min_gap_ms < 0:
        raise ValueError("Minimum gap cannot be negative.")
    q_gap = _ceil_ms(min_gap_ms, step_ms) if min_gap_ms > 0 else 0
    min_dur = max(1, step_ms)

    times = [
        [e.start_time.total_milliseconds, e.end_time.total_milliseconds]
        for e in entries
    ]
    groups = _group_indices(entries, same_style_layer_only, is_ass)
    for indices in groups.values():
        ordered = sorted(indices, key=lambda i: (times[i][0], times[i][1], i))
        for prev_i, cur_i in zip(ordered, ordered[1:]):
            prev_s, prev_e = times[prev_i]
            cur_s, cur_e = times[cur_i]
            if prev_e > cur_s - q_gap:
                # Prefer trimming previous end if it still leaves at least min_dur.
                candidate_prev_e = _floor_ms(cur_s - q_gap, step_ms)
                if candidate_prev_e >= prev_s + min_dur:
                    times[prev_i][1] = candidate_prev_e
                else:
                    new_prev_e = max(prev_e, _ceil_ms(prev_s + min_dur, step_ms))
                    times[prev_i][1] = new_prev_e
                    new_cur_s = _ceil_ms(new_prev_e + q_gap, step_ms)
                    times[cur_i][0] = new_cur_s
                    if cur_e < new_cur_s + min_dur:
                        times[cur_i][1] = _ceil_ms(new_cur_s + min_dur, step_ms)
    return [(s, e) for s, e in times]


def enforce_min_gap(
    entries,
    min_gap_ms: int = 80,
    step_ms: int = 1,
    same_style_layer_only: bool = True,
    is_ass: bool = False,
) -> list[tuple[int, int]]:
    """Widen small non-negative gaps (< ``min_gap_ms``) between adjacent cues."""
    if min_gap_ms < 0:
        raise ValueError("Minimum gap cannot be negative.")
    q_gap = _ceil_ms(min_gap_ms, step_ms) if min_gap_ms > 0 else 0
    min_dur = max(1, step_ms)

    times = [
        [e.start_time.total_milliseconds, e.end_time.total_milliseconds]
        for e in entries
    ]
    if q_gap == 0:
        return [(s, e) for s, e in times]

    orig_times = [(s, e) for s, e in times]
    groups = _group_indices(entries, same_style_layer_only, is_ass)
    for indices in groups.values():
        ordered = sorted(indices, key=lambda i: (times[i][0], times[i][1], i))
        pushed: set[int] = set()
        for prev_i, cur_i in zip(ordered, ordered[1:]):
            prev_s, prev_e = times[prev_i]
            cur_s, cur_e = times[cur_i]
            gap = cur_s - prev_e
            orig_gap = orig_times[cur_i][0] - orig_times[prev_i][1]
            cascade = (
                prev_i in pushed
                and gap < q_gap
                and (
                    orig_gap >= 0
                    or prev_s > cur_s
                    or prev_e > orig_times[prev_i][1]
                )
            )
            if (0 <= gap < q_gap) or cascade:
                candidate_prev_e = _floor_ms(cur_s - q_gap, step_ms)
                if candidate_prev_e >= prev_s + min_dur:
                    times[prev_i][1] = candidate_prev_e
                else:
                    new_cur_s = _ceil_ms(prev_e + q_gap, step_ms)
                    times[cur_i][0] = new_cur_s
                    if cur_e < new_cur_s + min_dur:
                        times[cur_i][1] = _ceil_ms(new_cur_s + min_dur, step_ms)
                    pushed.add(cur_i)
    return [(s, e) for s, e in times]


def snap_to_next(
    entries,
    positions: Optional[Iterable[int]] = None,
    step_ms: int = 1,
    max_gap_ms: Optional[int] = None,
    same_style_layer_only: bool = True,
    is_ass: bool = False,
) -> list[tuple[int, int]]:
    """Snap each selected cue's end time to the following cue's start time."""
    selected = set(range(len(entries))) if positions is None else set(positions)
    times = [
        [e.start_time.total_milliseconds, e.end_time.total_milliseconds]
        for e in entries
    ]
    groups = _group_indices(entries, same_style_layer_only, is_ass)
    for indices in groups.values():
        ordered = sorted(indices, key=lambda i: (times[i][0], times[i][1], i))
        for prev_i, cur_i in zip(ordered, ordered[1:]):
            if prev_i not in selected:
                continue
            prev_s, prev_e = times[prev_i]
            cur_s = times[cur_i][0]
            gap = cur_s - prev_e
            if gap > 0 and cur_s > prev_s and (max_gap_ms is None or gap <= max_gap_ms):
                snapped_e = _floor_ms(cur_s, step_ms)
                if snapped_e > prev_e and snapped_e > prev_s:
                    times[prev_i][1] = snapped_e
    return [(s, e) for s, e in times]
