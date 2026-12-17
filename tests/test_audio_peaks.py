"""Tests for the waveform peak extraction module (gsub.audio_peaks).

The pure functions (bucketing, cache keys, disk cache) run headless; the
WaveformLoader tests inject a fake ``av`` module (following the fake-object
patterns of test_extractors.py) so no real media files are required.
"""

import array
import os
import struct
import sys
import time
import types
from fractions import Fraction

import pytest

from gsub.audio_peaks import (
    BUCKETS_PER_SECOND,
    MAX_BUCKETS,
    MAX_DISK_CACHE_BYTES,
    MAX_MEMORY_CACHE_ENTRIES,
    RESAMPLE_RATE,
    WaveformLoader,
    _MEMORY_CACHE,
    cache_key,
    clear_memory_cache,
    compute_peaks_from_samples,
    default_cache_dir,
    disk_cache_load,
    disk_cache_save,
)


@pytest.fixture(autouse=True)
def _clean_memory_cache():
    clear_memory_cache()
    yield
    clear_memory_cache()


# --- pure bucketing ------------------------------------------------------- #


class TestComputePeaks:
    def test_alternating_extremes(self):
        samples = array.array("h", [0, 100, -100, 50, -50])
        peaks = compute_peaks_from_samples(samples, 5)
        assert peaks == [(-100, 100)]

    def test_multiple_buckets(self):
        samples = array.array("h", [1, -2, 3, -4, 5, -6, 7])
        peaks = compute_peaks_from_samples(samples, 2)
        assert peaks == [(-2, 1), (-4, 3), (-6, 5), (7, 7)]

    def test_negatives_tracked(self):
        samples = array.array("h", [-3000, -12000, -500])
        assert compute_peaks_from_samples(samples, 3) == [(-12000, -500)]

    def test_constant_signal(self):
        samples = array.array("h", [1000] * 10)
        assert compute_peaks_from_samples(samples, 10) == [(1000, 1000)]
        assert compute_peaks_from_samples(samples, 4) == [
            (1000, 1000), (1000, 1000), (1000, 1000),
        ]

    def test_empty(self):
        assert compute_peaks_from_samples(array.array("h"), 10) == []

    def test_invalid_bucket_size(self):
        samples = array.array("h", [1, 2, 3])
        assert compute_peaks_from_samples(samples, 0) == []
        assert compute_peaks_from_samples(samples, -5) == []

    def test_float_samples(self):
        assert compute_peaks_from_samples([0.5, -1.5, 2.0], 3) == [(-1.5, 2.0)]

    def test_bucket_larger_than_input(self):
        assert compute_peaks_from_samples([3, 1, 2], 100) == [(1, 3)]


# --- cache keys ------------------------------------------------------------- #


class TestCacheKey:
    def test_same_identity_same_key(self):
        assert cache_key("/a.mkv", 10, 1.0) == cache_key("/a.mkv", 10, 1.0)

    def test_different_size_or_mtime_differs(self):
        base = cache_key("/a.mkv", 10, 1.0)
        assert cache_key("/a.mkv", 11, 1.0) != base
        assert cache_key("/a.mkv", 10, 2.0) != base

    def test_different_path_differs(self):
        assert cache_key("/a.mkv", 10, 1.0) != cache_key("/b.mkv", 10, 1.0)

    def test_stream_index_part_of_key(self):
        base = cache_key("/a.mkv", 10, 1.0)
        # The default (None = first audio stream) must not collide with any
        # real stream index, and each dub gets its own key.
        assert cache_key("/a.mkv", 10, 1.0) == base
        assert cache_key("/a.mkv", 10, 1.0, 0) != base
        assert cache_key("/a.mkv", 10, 1.0, 1) != base
        assert cache_key("/a.mkv", 10, 1.0, 0) != cache_key("/a.mkv", 10, 1.0, 1)

    def test_relative_paths_normalised(self):
        assert cache_key("rel/x.mkv", 1, 1.0) == cache_key(
            os.path.abspath("rel/x.mkv"), 1, 1.0
        )


# --- disk cache -------------------------------------------------------------- #


class TestDiskCache:
    def test_round_trip(self, tmp_path):
        peaks = [(-12000, 12000), (0, 500), (-32768, 32767)]
        assert disk_cache_save(str(tmp_path), "k1", peaks, 100.0)
        loaded = disk_cache_load(str(tmp_path), "k1")
        assert loaded is not None
        assert loaded[0] == peaks
        assert loaded[1] == pytest.approx(100.0)

    def test_fractional_pps_round_trip(self, tmp_path):
        assert disk_cache_save(str(tmp_path), "k2", [(1, 2)], 83.333)
        _peaks, pps = disk_cache_load(str(tmp_path), "k2")
        assert abs(pps - 83.333) < 0.002

    def test_missing_file_is_miss(self, tmp_path):
        assert disk_cache_load(str(tmp_path), "nope") is None

    def test_corrupt_file_is_miss(self, tmp_path):
        path = tmp_path / "bad.gwf"
        path.write_bytes(b"garbage-not-a-waveform-file")
        assert disk_cache_load(str(tmp_path), "bad") is None

    def test_truncated_body_is_miss(self, tmp_path):
        peaks = [(i, i + 1) for i in range(100)]
        assert disk_cache_save(str(tmp_path), "short", peaks, 100.0)
        disk_file = tmp_path / "short.gwf"
        data = disk_file.read_bytes()
        disk_file.write_bytes(data[: len(data) - 8])
        assert disk_cache_load(str(tmp_path), "short") is None

    def test_wrong_magic_is_miss(self, tmp_path):
        (tmp_path / "magic.gwf").write_bytes(b"XXXXXXXX" + b"\x00" * 16)
        assert disk_cache_load(str(tmp_path), "magic") is None

    def test_old_format_cache_is_miss(self, tmp_path):
        # Files written by the previous cache generation (GSUBWAV1, 100/s)
        # must be ignored after the version bump: their buckets were placed
        # by sample count, not presentation time.
        old = struct.Struct("<8sII").pack(b"GSUBWAV1", 100_000, 1)
        old += array.array("h", [0, 0]).tobytes()
        (tmp_path / "old.gwf").write_bytes(old)
        assert disk_cache_load(str(tmp_path), "old") is None

    def test_float_peaks_clamped_to_int16(self, tmp_path):
        assert disk_cache_save(str(tmp_path), "f", [(1e9, -1e9)], 100.0)
        peaks, _pps = disk_cache_load(str(tmp_path), "f")
        assert peaks == [(32767, -32768)]

    def test_save_never_raises_on_bad_dir(self):
        # A file where a directory would go: saving must fail softly.
        assert not disk_cache_save("/dev/null/x", "k", [(0, 0)], 100.0)

    def test_default_cache_dir_expanded(self):
        assert "$" not in default_cache_dir()
        assert default_cache_dir().endswith(os.path.join("gsub", "waveforms"))


# --- fake av module ----------------------------------------------------------- #


class _FakePlane:
    def __init__(self, data):
        self._data = data

    def __bytes__(self):
        return self._data


class _FakeFrame:
    def __init__(self, samples_data, pts=None, time_base=None):
        self.planes = [_FakePlane(samples_data)]
        self.samples = len(samples_data) // 2
        self.pts = pts
        # Resampler output frames carry the output rate as their time base.
        self.time_base = time_base if time_base is not None else Fraction(
            1, RESAMPLE_RATE
        )


class _FakeResampler:
    def resample(self, frame):
        return [frame]


class _FakeStream:
    def __init__(self, index=0, stream_type="audio"):
        self.index = index
        self.type = stream_type


class _FakeContainer:
    def __init__(self, frames, duration_us=0, streams=None):
        self.streams = streams if streams is not None else [_FakeStream(0)]
        self._frames = frames
        self.duration = duration_us
        self.closed = False
        self.decoded_stream = None

    def decode(self, stream):
        self.decoded_stream = stream
        yield from self._frames

    def close(self):
        self.closed = True


def _sine_frame(values):
    return _FakeFrame(array.array("h", values).tobytes())


def _tone_frame(amplitude, n_samples, start_s=None):
    """A frame of ``n_samples`` alternating +/- amplitude samples.

    With *start_s* the frame carries the matching ``pts`` on the resampler's
    time base; without it the frame has no timestamp at all (exercising the
    extrapolation fallback).
    """
    pts = None
    if start_s is not None:
        pts = int(round(start_s * RESAMPLE_RATE))
    return _FakeFrame(
        array.array("h", [amplitude, -amplitude] * (n_samples // 2)).tobytes(),
        pts=pts,
    )


def _make_fake_av(container_factory):
    fake = types.ModuleType("av")
    fake.open = container_factory
    fake.AudioResampler = lambda **kwargs: _FakeResampler()
    return fake


@pytest.fixture
def fake_av(monkeypatch):
    holders = {}

    def install(container_factory):
        fake = _make_fake_av(container_factory)
        monkeypatch.setitem(sys.modules, "av", fake)
        return fake

    holders["install"] = install
    return install


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class TestWaveformLoaderFakeAv:
    def test_success_produces_peaks(self, fake_av, tmp_path):
        media = tmp_path / "a.mkv"
        media.write_bytes(b"x" * 10)
        # One second of a square-ish wave in four frames.
        frames = [
            _sine_frame([12000, -12000] * (RESAMPLE_RATE // 8)),
        ] * 4
        fake_av(lambda path: _FakeContainer(frames, duration_us=1_000_000))

        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media))
        assert _wait_until(loader.is_done)
        assert not loader.has_failed()
        peaks, pps = loader.get_result()
        assert peaks
        assert min(p[0] for p in peaks) == -12000
        assert max(p[1] for p in peaks) == 12000
        assert pps == pytest.approx(BUCKETS_PER_SECOND, rel=0.01)
        assert len(peaks) == pytest.approx(BUCKETS_PER_SECOND, abs=10)

    def test_bucket_count_scales_with_resolution(self, fake_av, tmp_path):
        media = tmp_path / "rate.mkv"
        media.write_bytes(b"x" * 10)
        # Exactly one second of samples: one bucket per 1/pps slice.
        frames = [_sine_frame([300, -300] * (RESAMPLE_RATE // 2))]
        fake_av(lambda path: _FakeContainer(frames, duration_us=1_000_000))

        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media))
        assert _wait_until(loader.is_done)
        peaks, pps = loader.get_result()
        assert pps == pytest.approx(BUCKETS_PER_SECOND, rel=0.01)
        assert len(peaks) == pytest.approx(BUCKETS_PER_SECOND, abs=2)

    def test_pts_offset_stream_starts_with_silence(self, fake_av, tmp_path):
        media = tmp_path / "offset.mkv"
        media.write_bytes(b"x" * 10)
        # One second of loud audio whose first frame starts at t=0.25 s
        # (stream start offset): buckets before it are silence, the audio
        # lands at its absolute time instead of shifting left to t=0.
        frames = [_tone_frame(12000, RESAMPLE_RATE, start_s=0.25)]
        fake_av(lambda path: _FakeContainer(frames, duration_us=2_000_000))

        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media))
        assert _wait_until(loader.is_done)
        peaks, pps = loader.get_result()
        first_loud = next(i for i, p in enumerate(peaks) if p != (0, 0))
        assert first_loud == pytest.approx(0.25 * pps, abs=1)
        assert peaks[:first_loud] == [(0, 0)] * first_loud
        # 0.25 s of silence + 1 s of audio, nothing more.
        assert len(peaks) == pytest.approx(1.25 * pps, abs=2)

    def test_pts_gap_becomes_silence_not_shift(self, fake_av, tmp_path):
        media = tmp_path / "gap.mkv"
        media.write_bytes(b"x" * 10)
        # Loud audio at 0-0.5 s and 1.0-1.5 s: the missing 0.5 s in between
        # must show up as silence buckets, not compact the second burst left.
        frames = [
            _tone_frame(9000, RESAMPLE_RATE // 2, start_s=0.0),
            _tone_frame(4000, RESAMPLE_RATE // 2, start_s=1.0),
        ]
        fake_av(lambda path: _FakeContainer(frames, duration_us=2_000_000))

        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media))
        assert _wait_until(loader.is_done)
        peaks, pps = loader.get_result()
        half = int(0.5 * pps)
        assert peaks[half - 1] == (-9000, 9000)
        assert peaks[half] == (0, 0)
        assert peaks[2 * half - 1] == (0, 0)
        assert peaks[2 * half] == (-4000, 4000)
        assert len(peaks) == 3 * half

    def test_pts_priming_does_not_shift_wave(self, fake_av, tmp_path):
        media = tmp_path / "priming.mkv"
        media.write_bytes(b"x" * 10)
        # The first packet carries encoder priming: a negative pts whose
        # samples overlap the real first frame (which starts at t=0).
        frames = [
            _tone_frame(1000, 2048, start_s=-1024 / RESAMPLE_RATE),
            _tone_frame(12000, RESAMPLE_RATE // 2, start_s=0.0),
        ]
        fake_av(lambda path: _FakeContainer(frames, duration_us=1_000_000))

        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media))
        assert _wait_until(loader.is_done)
        peaks, pps = loader.get_result()
        # The real frame spans 0-0.5 s: with sample-count bucketing the
        # priming samples would push its tail past 0.5 s instead.
        assert len(peaks) == pytest.approx(0.5 * pps, abs=1)
        assert peaks[0] == (-1000, 1000)  # clipped priming remainder
        assert peaks[int(pps) // 4] == (-12000, 12000)  # real audio in place
        assert peaks[-1] == (-12000, 12000)

    def test_missing_pts_continues_at_previous_end(self, fake_av, tmp_path):
        media = tmp_path / "nopts.mkv"
        media.write_bytes(b"x" * 10)
        # The second frame carries no timestamp: it must continue at the end
        # of the first (0.5 s), never before it.
        frames = [
            _tone_frame(12000, RESAMPLE_RATE // 2, start_s=0.0),
            _sine_frame([-6000, 6000] * (RESAMPLE_RATE // 4)),
        ]
        fake_av(lambda path: _FakeContainer(frames, duration_us=1_000_000))

        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media))
        assert _wait_until(loader.is_done)
        peaks, pps = loader.get_result()
        half = int(0.5 * pps)
        assert peaks[half - 1] == (-12000, 12000)
        assert peaks[half] == (-6000, 6000)
        assert len(peaks) == 2 * half

    def test_pathological_timestamp_gap_stops_early(self, fake_av, tmp_path):
        media = tmp_path / "jump.mkv"
        media.write_bytes(b"x" * 10)
        # A second frame claiming to start hours later must not allocate the
        # bucket cap's worth of silence; the decode just stops.
        frames = [
            _tone_frame(12000, RESAMPLE_RATE // 10, start_s=0.0),
            _tone_frame(12000, RESAMPLE_RATE // 10, start_s=10_000_000.0),
        ]
        fake_av(lambda path: _FakeContainer(frames, duration_us=0))

        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media))
        assert _wait_until(loader.is_done)
        assert not loader.has_failed()
        peaks, pps = loader.get_result()
        assert len(peaks) == int(0.1 * pps)
        assert len(peaks) < MAX_BUCKETS

    def test_duration_bucket_cap(self, fake_av, tmp_path):
        media = tmp_path / "long.mkv"
        media.write_bytes(b"x" * 10)
        fake_av(lambda path: _FakeContainer([], duration_us=0))
        # duration_hint alone drives the cap: 600k buckets / 10h of audio.
        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media), duration_hint=3600 * 10)
        assert _wait_until(loader.is_done)
        _peaks, pps = loader.get_result()
        assert pps <= MAX_BUCKETS / (3600 * 10) + 1e-6

    def test_exception_marks_failed(self, fake_av, tmp_path):
        media = tmp_path / "bad.mkv"
        media.write_bytes(b"x" * 10)

        def boom(_path):
            raise RuntimeError("weird codec")

        fake_av(boom)
        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media))
        assert _wait_until(loader.is_done)
        assert loader.has_failed()
        assert loader.get_result() is None

    def test_no_audio_stream_marks_failed(self, fake_av, tmp_path):
        media = tmp_path / "novideo.mkv"
        media.write_bytes(b"x" * 10)
        fake_av(lambda path: _FakeContainer([], streams=[]))
        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media))
        assert _wait_until(loader.is_done)
        assert loader.has_failed()
        assert loader.get_result() is None

    def test_decodes_requested_stream_index(self, fake_av, tmp_path):
        media = tmp_path / "multi.mkv"
        media.write_bytes(b"x" * 10)
        streams = [_FakeStream(0, "video"), _FakeStream(1), _FakeStream(3)]
        holder = {}

        def factory(path):
            holder["container"] = _FakeContainer(
                [_tone_frame(9000, RESAMPLE_RATE // 2, start_s=0.0)],
                duration_us=1_000_000,
                streams=streams,
            )
            return holder["container"]

        fake_av(factory)
        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media), stream_index=3)
        assert _wait_until(loader.is_done)
        assert not loader.has_failed()
        assert holder["container"].decoded_stream is streams[2]
        assert holder["container"].decoded_stream.index == 3

    def test_default_decodes_first_audio_stream(self, fake_av, tmp_path):
        media = tmp_path / "multi2.mkv"
        media.write_bytes(b"x" * 10)
        streams = [_FakeStream(0, "video"), _FakeStream(1), _FakeStream(3)]
        holder = {}

        def factory(path):
            holder["container"] = _FakeContainer(
                [], duration_us=0, streams=streams
            )
            return holder["container"]

        fake_av(factory)
        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media))
        assert _wait_until(loader.is_done)
        assert holder["container"].decoded_stream is streams[1]

    def test_missing_stream_index_marks_failed(self, fake_av, tmp_path):
        media = tmp_path / "missing.mkv"
        media.write_bytes(b"x" * 10)
        streams = [_FakeStream(0, "video"), _FakeStream(1)]
        fake_av(lambda path: _FakeContainer([], streams=streams))
        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media), stream_index=9)
        assert _wait_until(loader.is_done)
        assert loader.has_failed()
        assert loader.get_result() is None

    def test_cancel_stops_early(self, fake_av, tmp_path):
        media = tmp_path / "c.mkv"
        media.write_bytes(b"x" * 10)

        def many_frames(_stream):
            # Long enough that the decode cannot finish before the cancel.
            for i in range(4000):
                time.sleep(0.002)
                yield _sine_frame([i % 1000, -(i % 1000)] * 8)

        def factory(path):
            container = _FakeContainer([], duration_us=1_000_000)
            container.decode = lambda s: many_frames(s)
            return container

        fake_av(factory)
        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media))
        # Wait until at least one frame has been processed, then cancel.
        assert _wait_until(lambda: loader.get_progress() > 0)
        loader.cancel()
        assert _wait_until(loader.is_done)
        assert loader.was_cancelled()
        assert loader.get_result() is None
        assert not loader.has_failed()

    def test_disk_cache_written_and_reused(self, fake_av, tmp_path):
        media = tmp_path / "cached.mkv"
        media.write_bytes(b"x" * 10)
        load_count = {"n": 0}

        def factory(_path):
            load_count["n"] += 1
            return _FakeContainer(
                [_sine_frame([500, -500] * (RESAMPLE_RATE // 4))] * 4,
                duration_us=1_000_000,
            )

        fake_av(factory)
        cache_dir = str(tmp_path / "cache")
        loader = WaveformLoader(cache_dir=cache_dir)
        loader.start(str(media))
        assert _wait_until(loader.is_done)
        first = loader.get_result()

        # A fresh loader (empty memory cache) must hit the disk cache instead
        # of decoding again.
        loader2 = WaveformLoader(cache_dir=cache_dir)
        loader2.start(str(media))
        assert loader2.is_done()
        assert loader2.get_result()[0] == first[0]
        assert load_count["n"] == 1

    def test_memory_cache_hit_after_stat(self, fake_av, tmp_path):
        media = tmp_path / "mem.mkv"
        media.write_bytes(b"x" * 10)
        calls = {"n": 0}

        def factory(_path):
            calls["n"] += 1
            return _FakeContainer([], duration_us=0)

        fake_av(factory)
        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media))
        assert _wait_until(loader.is_done)

        loader2 = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader2.start(str(media))
        assert loader2.is_done()
        assert calls["n"] == 1

    def test_cache_separated_per_stream(self, fake_av, tmp_path):
        media = tmp_path / "dubs.mkv"
        media.write_bytes(b"x" * 10)
        calls = {"n": 0}

        def factory(_path):
            calls["n"] += 1
            return _FakeContainer(
                [_sine_frame([500, -500] * (RESAMPLE_RATE // 4))] * 4,
                duration_us=1_000_000,
                streams=[_FakeStream(0, "video"), _FakeStream(1), _FakeStream(2)],
            )

        fake_av(factory)
        cache_dir = str(tmp_path / "cache")
        first = WaveformLoader(cache_dir=cache_dir)
        first.start(str(media), stream_index=1)
        assert _wait_until(first.is_done)
        assert calls["n"] == 1

        # Same file, other dub: the stream-1 cache must not be reused.
        second = WaveformLoader(cache_dir=cache_dir)
        second.start(str(media), stream_index=2)
        assert _wait_until(second.is_done)
        assert calls["n"] == 2

        # ...but the same stream hits the memory cache.
        third = WaveformLoader(cache_dir=cache_dir)
        third.start(str(media), stream_index=1)
        assert third.is_done()
        assert calls["n"] == 2

    def test_old_cache_file_is_not_reused(self, fake_av, tmp_path):
        media = tmp_path / "stale.mkv"
        media.write_bytes(b"x" * 10)
        calls = {"n": 0}

        def factory(_path):
            calls["n"] += 1
            return _FakeContainer(
                [_sine_frame([700, -700] * (RESAMPLE_RATE // 4))] * 4,
                duration_us=1_000_000,
            )

        fake_av(factory)
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        # A cache file exactly as the previous format wrote it (GSUBWAV1
        # magic, 100 buckets/s) sitting at the current key's path.
        stat = os.stat(str(media))
        key = cache_key(str(media), stat.st_size, stat.st_mtime)
        old = struct.Struct("<8sII").pack(b"GSUBWAV1", 100_000, 1)
        old += array.array("h", [0, 0]).tobytes()
        (cache_dir / f"{key}.gwf").write_bytes(old)

        loader = WaveformLoader(cache_dir=str(cache_dir))
        loader.start(str(media))
        assert _wait_until(loader.is_done)
        assert not loader.has_failed()
        assert calls["n"] == 1  # stale file ignored, decoded fresh
        peaks, pps = loader.get_result()
        assert pps == pytest.approx(BUCKETS_PER_SECOND, rel=0.01)
        assert peaks and peaks != [(0, 0)]

    def test_missing_file_marks_failed(self, tmp_path):
        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(tmp_path / "does-not-exist.mkv"))
        assert _wait_until(loader.is_done)
        assert loader.has_failed()
        assert loader.get_result() is None

    def test_progress_reaches_one(self, fake_av, tmp_path):
        media = tmp_path / "p.mkv"
        media.write_bytes(b"x" * 10)
        fake_av(lambda path: _FakeContainer(
            [_sine_frame([100, -100] * (RESAMPLE_RATE // 4))] * 4,
            duration_us=1_000_000,
        ))
        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media))
        assert _wait_until(loader.is_done)
        assert loader.get_progress() == 1.0


class TestHeaderFormat:
    def test_header_layout(self):
        # Locks the on-disk header: magic + pps_milli + count, little endian.
        from gsub.audio_peaks import _HEADER, _CACHE_MAGIC

        assert _HEADER.format == "<8sII"
        assert _CACHE_MAGIC == b"GSUBWAV2"
        assert _HEADER.size == 16
        assert struct.calcsize("<8sII") == 16


class TestCacheLimitsAndFfmpegFallback:
    def test_memory_cache_lru_eviction(self, fake_av, tmp_path):
        assert MAX_MEMORY_CACHE_ENTRIES == 8
        cache_dir = tmp_path / "cache"
        files = []
        keys = []
        fake_av(lambda path: _FakeContainer(
            [_sine_frame([100, -100] * (RESAMPLE_RATE // 8))],
            duration_us=250_000,
        ))
        for i in range(MAX_MEMORY_CACHE_ENTRIES + 2):
            media = tmp_path / f"f_{i}.mkv"
            media.write_bytes(b"x" * (10 + i))
            files.append(media)
            st = os.stat(media)
            keys.append(cache_key(str(media), st.st_size, st.st_mtime))
            loader = WaveformLoader(cache_dir=str(cache_dir))
            loader.start(str(media))
            assert _wait_until(loader.is_done)

        # Total cached entries never exceeds MAX_MEMORY_CACHE_ENTRIES.
        assert len(_MEMORY_CACHE) == MAX_MEMORY_CACHE_ENTRIES
        # First two entries were evicted; latest ones remain.
        assert keys[0] not in _MEMORY_CACHE
        assert keys[1] not in _MEMORY_CACHE
        assert keys[-1] in _MEMORY_CACHE

        # Accessing keys[2] promotes it so keys[3] is evicted on the next insert.
        loader_hit = WaveformLoader(cache_dir=str(cache_dir))
        loader_hit.start(str(files[2]))
        assert loader_hit.is_done()
        extra = tmp_path / "extra.mkv"
        extra.write_bytes(b"x" * 99)
        loader_extra = WaveformLoader(cache_dir=str(cache_dir))
        loader_extra.start(str(extra))
        assert _wait_until(loader_extra.is_done)
        assert keys[2] in _MEMORY_CACHE
        assert keys[3] not in _MEMORY_CACHE

    def test_disk_cache_eviction_deletes_oldest_by_mtime(self, tmp_path):
        assert MAX_DISK_CACHE_BYTES == 200 * 1024 * 1024
        peaks = [(i, i + 1) for i in range(20)]  # 16 header + 80 body = 96 bytes
        assert disk_cache_save(str(tmp_path), "old", peaks, 100.0, max_bytes=200)
        assert disk_cache_save(str(tmp_path), "mid", peaks, 100.0, max_bytes=200)
        os.utime(tmp_path / "old.gwf", (1000, 1000))
        os.utime(tmp_path / "mid.gwf", (2000, 2000))

        # Saving a third 96-byte file puts total at 288 > 200; "old.gwf" must go.
        assert disk_cache_save(str(tmp_path), "new", peaks, 100.0, max_bytes=200)
        assert not (tmp_path / "old.gwf").exists()
        assert (tmp_path / "mid.gwf").exists()
        assert (tmp_path / "new.gwf").exists()

    def test_waveform_loader_honors_custom_max_disk_cache_bytes(self, fake_av, tmp_path):
        cache_dir = tmp_path / "cache"
        fake_av(lambda path: _FakeContainer(
            [_sine_frame([500, -500] * (RESAMPLE_RATE // 4))] * 4,
            duration_us=1_000_000,
        ))

        # Each 2s waveform (4 * RESAMPLE_RATE//4 pairs = 16000 samples) is 1616 bytes
        # on disk (16 header + 400*4 payload). A 2000-byte limit fits one file,
        # so saving a second must evict the first.
        media1 = tmp_path / "m1.mkv"
        media1.write_bytes(b"a" * 10)
        loader1 = WaveformLoader(cache_dir=str(cache_dir), max_disk_cache_bytes=2000)
        loader1.start(str(media1))
        assert _wait_until(loader1.is_done)

        st1 = os.stat(media1)
        key1 = cache_key(str(media1), st1.st_size, st1.st_mtime)
        gwf1 = cache_dir / f"{key1}.gwf"
        assert gwf1.exists()
        os.utime(gwf1, (1000, 1000))

        media2 = tmp_path / "m2.mkv"
        media2.write_bytes(b"b" * 11)
        loader2 = WaveformLoader(cache_dir=str(cache_dir), max_disk_cache_bytes=2000)
        loader2.start(str(media2))
        assert _wait_until(loader2.is_done)

        st2 = os.stat(media2)
        key2 = cache_key(str(media2), st2.st_size, st2.st_mtime)
        gwf2 = cache_dir / f"{key2}.gwf"
        assert not gwf1.exists()
        assert gwf2.exists()

    def test_ffmpeg_fallback_when_pyav_fails(self, fake_av, monkeypatch, tmp_path):
        import io
        import subprocess
        import gsub.audio_peaks as audio_peaks

        media = tmp_path / "-weird:fallback.mkv"
        media.write_bytes(b"x" * 10)

        def boom(_path):
            raise RuntimeError("pyav cannot decode")

        fake_av(boom)

        pcm = array.array("h", [5000, -5000] * (RESAMPLE_RATE // 4)).tobytes()
        calls = []

        class _FakePopen:
            def __init__(self, cmd, **kwargs):
                calls.append((cmd, kwargs))
                self.stdout = io.BytesIO(pcm)
                self.stderr = io.BytesIO(b"")
                self.returncode = 0
                self.terminated = False

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.terminated = True

        monkeypatch.setattr(audio_peaks.subprocess, "Popen", _FakePopen)

        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media), duration_hint=0.5, stream_index=2)
        assert _wait_until(loader.is_done)
        assert not loader.has_failed()
        assert len(calls) == 1
        cmd, kwargs = calls[0]
        assert cmd[0] == "ffmpeg"
        assert "-nostdin" in cmd
        assert kwargs.get("stdin") == subprocess.DEVNULL
        assert cmd[cmd.index("-i") + 1] == f"file:{os.path.abspath(str(media))}"
        assert "-map" in cmd and cmd[cmd.index("-map") + 1] == "0:2"
        assert cmd[cmd.index("-f") + 1] == "s16le"
        peaks, pps = loader.get_result()
        assert peaks
        assert min(p[0] for p in peaks) == -5000
        assert max(p[1] for p in peaks) == 5000
        assert pps == pytest.approx(BUCKETS_PER_SECOND, rel=0.01)

    def test_ffmpeg_fallback_failure_marks_failed(self, fake_av, monkeypatch, tmp_path):
        import io
        import gsub.audio_peaks as audio_peaks

        media = tmp_path / "broken.mkv"
        media.write_bytes(b"x" * 10)
        fake_av(lambda _p: (_ for _ in ()).throw(RuntimeError("pyav fail")))

        class _FailPopen:
            def __init__(self, cmd, **kwargs):
                self.stdout = io.BytesIO(b"")
                self.stderr = io.BytesIO(b"invalid stream")
                self.returncode = 1

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def terminate(self):
                pass

            def kill(self):
                pass

        monkeypatch.setattr(audio_peaks.subprocess, "Popen", _FailPopen)

        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader.start(str(media))
        assert _wait_until(loader.is_done)
        assert loader.has_failed()
        assert loader.get_result() is None

    def test_ffmpeg_fallback_streams_odd_chunks_reports_progress_and_caps_buckets(
        self, monkeypatch, tmp_path
    ):
        import gsub.audio_peaks as audio_peaks

        # Odd-sized chunks test carry-byte alignment across reads, plus progress updates.
        pcm = array.array("h", [3000, -3000] * (RESAMPLE_RATE // 2)).tobytes()

        class _OddChunkStream:
            def __init__(self, data):
                self._data = data
                self._pos = 0

            def read(self, _n):
                if self._pos >= len(self._data):
                    return b""
                chunk = self._data[self._pos:self._pos + 1023]
                self._pos += len(chunk)
                return chunk

            def close(self):
                pass

        class _StreamingPopen:
            def __init__(self, cmd, **kwargs):
                self.stdout = _OddChunkStream(pcm)
                self.stderr = _OddChunkStream(b"")
                self.returncode = 0
                self.terminated = False

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.terminated = True

        monkeypatch.setattr(audio_peaks.subprocess, "Popen", _StreamingPopen)
        progress_values = []
        media = tmp_path / "stream.mkv"
        media.write_bytes(b"x")
        outcome = audio_peaks._decode_audio_peaks_ffmpeg(
            str(media),
            duration_hint=1.0,
            cancel_event=None,
            progress_cb=progress_values.append,
        )
        assert outcome is not None
        peaks, pps, _samples = outcome
        assert all(p == (-3000, 3000) for p in peaks)
        assert pps == pytest.approx(BUCKETS_PER_SECOND, rel=0.01)
        assert any(0.0 < v < 1.0 for v in progress_values)
        assert progress_values[-1] == 1.0

        # Cap enforcement: infinite PCM stream stops at MAX_BUCKETS and terminates ffmpeg.
        monkeypatch.setattr(audio_peaks, "MAX_BUCKETS", 10)
        terminated_flag = {"called": False}

        class _InfiniteStream:
            def read(self, n):
                return array.array("h", [100, -100] * (n // 4)).tobytes()

            def close(self):
                pass

        class _InfinitePopen(_StreamingPopen):
            def __init__(self, cmd, **kwargs):
                self.stdout = _InfiniteStream()
                self.stderr = _OddChunkStream(b"")
                self.returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                terminated_flag["called"] = True
                self.returncode = -15

        monkeypatch.setattr(audio_peaks.subprocess, "Popen", _InfinitePopen)
        capped_outcome = audio_peaks._decode_audio_peaks_ffmpeg(
            str(media), duration_hint=None, cancel_event=None
        )
        assert capped_outcome is not None
        assert len(capped_outcome[0]) == 10
        assert terminated_flag["called"] is True

    def test_ffmpeg_fallback_cancel_terminates_live_subprocess_promptly(
        self, fake_av, monkeypatch, tmp_path
    ):
        import subprocess
        import gsub.audio_peaks as audio_peaks

        media = tmp_path / "slow.mkv"
        media.write_bytes(b"x" * 10)
        fake_av(lambda _p: (_ for _ in ()).throw(RuntimeError("pyav fail")))

        real_popen = subprocess.Popen
        spawned = []

        def slow_popen(_cmd, **kwargs):
            proc = real_popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                **kwargs,
            )
            spawned.append(proc)
            return proc

        monkeypatch.setattr(audio_peaks.subprocess, "Popen", slow_popen)

        loader = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        t0 = time.monotonic()
        loader.start(str(media))
        assert _wait_until(lambda: len(spawned) == 1)
        loader.cancel()
        assert _wait_until(loader.is_done, timeout=3.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0
        assert loader.was_cancelled()
        assert not loader.has_failed()
        assert loader.get_result() is None
        assert spawned[0].poll() is not None

    def test_disk_cache_lru_hit_promotion_corrupt_count_atomic_and_keep_path(
        self, tmp_path, monkeypatch
    ):
        from gsub.audio_peaks import _CACHE_MAGIC, _HEADER

        peaks = [(i, i + 1) for i in range(20)]  # 16 header + 80 body = 96 bytes
        assert disk_cache_save(str(tmp_path), "old", peaks, 100.0, max_bytes=200)
        assert disk_cache_save(str(tmp_path), "mid", peaks, 100.0, max_bytes=200)
        os.utime(tmp_path / "old.gwf", (1000, 1000))
        os.utime(tmp_path / "mid.gwf", (2000, 2000))

        # Reading "old" promotes its mtime so "mid" is evicted next (genuine LRU).
        assert disk_cache_load(str(tmp_path), "old") is not None
        assert disk_cache_save(str(tmp_path), "new", peaks, 100.0, max_bytes=200)
        assert (tmp_path / "old.gwf").exists()
        assert not (tmp_path / "mid.gwf").exists()
        assert (tmp_path / "new.gwf").exists()

        # Corrupt huge count header (> MAX_BUCKETS) must return None without MemoryError.
        corrupt = _HEADER.pack(_CACHE_MAGIC, 100_000, 0xFFFFFFFF)
        (tmp_path / "corrupt.gwf").write_bytes(corrupt)
        assert disk_cache_load(str(tmp_path), "corrupt") is None

        # Never self-evict keep_path even if a single saved file exceeds max_bytes.
        assert disk_cache_save(str(tmp_path), "solo", peaks, 100.0, max_bytes=10)
        assert (tmp_path / "solo.gwf").exists()
        assert not (tmp_path / "old.gwf").exists()
        assert not (tmp_path / "new.gwf").exists()

        # Atomic save cleans up temp file on os.replace failure.
        monkeypatch.setattr(os, "replace", lambda _s, _d: (_ for _ in ()).throw(OSError("boom")))
        assert not disk_cache_save(str(tmp_path), "fail", peaks, 100.0)
        assert not any(p.name.endswith(".tmp") for p in tmp_path.iterdir())

    def test_no_ffmpeg_fallback_on_missing_file_or_missing_stream_and_cache_isolation(
        self, fake_av, monkeypatch, tmp_path
    ):
        import gsub.audio_peaks as audio_peaks

        ffmpeg_called = {"n": 0}

        def fail_if_called(*args, **kwargs):
            ffmpeg_called["n"] += 1
            raise AssertionError("ffmpeg fallback should not run")

        monkeypatch.setattr(audio_peaks, "_decode_audio_peaks_ffmpeg", fail_if_called)

        # Missing file -> no ffmpeg fallback
        loader_missing = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader_missing.start(str(tmp_path / "nonexistent.mkv"))
        assert _wait_until(loader_missing.is_done)
        assert loader_missing.has_failed()
        assert ffmpeg_called["n"] == 0

        # No audio stream -> no ffmpeg fallback
        media = tmp_path / "noaudio.mkv"
        media.write_bytes(b"x" * 10)
        fake_av(lambda _p: _FakeContainer([], streams=[_FakeStream(0, "video")]))
        loader_nostream = WaveformLoader(cache_dir=str(tmp_path / "cache"))
        loader_nostream.start(str(media))
        assert _wait_until(loader_nostream.is_done)
        assert loader_nostream.has_failed()
        assert ffmpeg_called["n"] == 0

        # Mutating returned peaks must not corrupt _MEMORY_CACHE on fresh or disk-hit loads.
        media2 = tmp_path / "iso.mkv"
        media2.write_bytes(b"y" * 10)
        fake_av(lambda _p: _FakeContainer(
            [_sine_frame([500, -500] * (RESAMPLE_RATE // 8))],
            duration_us=250_000,
        ))
        cache_dir = str(tmp_path / "cache2")
        loader_fresh = WaveformLoader(cache_dir=cache_dir)
        loader_fresh.start(str(media2))
        assert _wait_until(loader_fresh.is_done)
        peaks_fresh, _ = loader_fresh.get_result()
        original_first = peaks_fresh[0]
        peaks_fresh[0] = (9999, 9999)

        # Memory hit returns unmutated data
        loader_mem = WaveformLoader(cache_dir=cache_dir)
        loader_mem.start(str(media2))
        assert loader_mem.is_done()
        assert loader_mem.get_result()[0][0] == original_first

        # Clear memory cache -> disk hit -> mutate returned list -> next memory hit stays intact
        clear_memory_cache()
        loader_disk = WaveformLoader(cache_dir=cache_dir)
        loader_disk.start(str(media2))
        assert loader_disk.is_done()
        peaks_disk, _ = loader_disk.get_result()
        peaks_disk[0] = (-9999, -9999)

        loader_mem2 = WaveformLoader(cache_dir=cache_dir)
        loader_mem2.start(str(media2))
        assert loader_mem2.is_done()
        assert loader_mem2.get_result()[0][0] == original_first
