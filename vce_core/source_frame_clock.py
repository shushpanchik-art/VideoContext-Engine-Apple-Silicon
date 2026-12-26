"""Bind source AVFrame.pts to OpenCV's complete presentation-order decode.
No packet=frame or fps assumption; unsupported sources retain ordinary OCR.
"""

import math
import os
import select
import subprocess
from array import array
from fractions import Fraction
from pathlib import Path


def stat_key(path):
    s = os.stat(path)
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


class SourceFrameIndex:
    def __init__(self, path, timeline):
        self.path = str(Path(path).resolve())
        self.stat = stat_key(path)
        self.start = timeline["single_source_start_pts"]
        self.base = Fraction(timeline["time_base"])
        if type(self.start) is not int or self.base <= 0:
            raise ValueError("missing single-stream source clock")
        self.base_string = f"{self.base.numerator}/{self.base.denominator}"
        self.scale = float(self.base)
        self.eps = min(1e-8, self.scale / 4)
        self.ticks = array("q")
        self.ready = False

    def matches(self, i, tick, relative):
        want = (tick - self.start) * self.scale
        return (
            math.isfinite(relative)
            and abs(relative - want) <= self.eps
            and math.ulp(want) < self.scale / 2
        )

    def identity(self, path, i, relative):
        if (
            not self.ready
            or not self.same_file(path)
            or not 0 <= i < len(self.ticks)
            or not self.matches(i, self.ticks[i], relative)
        ):
            return None
        return dict(
            source_pts=self.ticks[i],
            source_time_base=self.base_string,
            source_ordinal=i,
        )

    def same_file(self, path):
        try:
            return self.path == str(Path(path).resolve()) and self.stat == stat_key(
                path
            )
        except OSError:
            return False


class SourceFrameTailMismatch(ValueError):
    def __init__(self, source_tick):
        super().__init__("A later source frame was not decoded")
        self.source_tick = source_tick


class SourceFrameScan:
    def __init__(self, path, timeline, timeout):
        self.index = SourceFrameIndex(path, timeline)
        # Benchmarked on the target Mac; never request more than the machine has.
        threads = str(min(4, os.cpu_count() or 1))
        self.proc = subprocess.Popen(
            [
                timeline["ffprobe"],
                "-v",
                "error",
                "-threads",
                threads,
                "-skip_idct",
                "all",
                "-skip_loop_filter",
                "all",
                "-select_streams",
                "v:0",
                "-show_frames",
                "-show_entries",
                "frame=pts",
                "-of",
                "compact=p=1:nk=0",
                str(path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.timeout = timeout
        self.buffer = b""

    def _kill(self):
        try:
            self.proc.kill()
        except ProcessLookupError:
            pass

    def close(self):
        self._kill()
        self.proc.stdout.close()
        self.proc.wait()

    def _read_tick(self):
        fd = self.proc.stdout.fileno()
        while True:
            if b"\n" not in self.buffer:
                if not select.select([fd], [], [], self.timeout)[0]:
                    raise TimeoutError("frame oracle did not produce data")
                chunk = os.read(fd, 65536)
                if not chunk:
                    if self.buffer.strip():
                        raise ValueError("partial oracle row")
                    return None
                self.buffer += chunk
                if b"\n" not in self.buffer and len(self.buffer) > 1024 * 1024:
                    raise ValueError("invalid ffprobe compact row")
                continue
            row, self.buffer = self.buffer.split(b"\n", 1)
            if not row.startswith(b"frame|"):
                if row == b"frame":
                    raise ValueError("frame missing timestamp")
                continue
            pts = [
                int(x[4:])
                for x in row.rstrip(b"\r").split(b"|")[1:]
                if x.startswith(b"pts=")
            ]
            if len(pts) != 1:
                raise ValueError("missing frame source pts")
            return pts[0]

    def first_tick(self):
        """Read the actual first displayed source frame without consuming it."""
        if self.index.ticks:
            return self.index.ticks[0]
        tick = getattr(self, "_first_pending", None)
        if tick is None:
            tick = self._read_tick()
            if tick is None:
                raise ValueError("No actual displayed source frame")
            self._first_pending = tick
        return tick

    def consume(self, relative):
        ix = self.index
        tick = getattr(self, "_first_pending", None)
        if tick is None:
            tick = self._read_tick()
        else:
            self._first_pending = None
        if (
            tick is None
            or not ix.matches(len(ix.ticks), tick, relative)
            or (ix.ticks and tick <= ix.ticks[-1])
        ):
            raise ValueError("decoded frame clock differs")
        ix.ticks.append(tick)

    def finish(self, *, paired_source=None):
        ix = self.index
        extra = self._read_tick()
        if extra is not None:
            # Scene detection may surface only a positively observed later
            # frame for the same source that opened the primary decoder.
            if (paired_source == ix.stat and ix.ticks and extra > ix.ticks[-1]
                    and ix.same_file(ix.path) and self.proc.poll() in (None, 0)):
                raise SourceFrameTailMismatch(extra)
            raise ValueError("source frame count differs")
        try:
            returncode = self.proc.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired as error:
            raise TimeoutError("source frame oracle stalled on exit") from error
        if returncode != 0 or not ix.ticks or not ix.same_file(ix.path):
            raise ValueError("source frame stream/count differs")
        ix.ready = True
        return ix


source_snapshot = stat_key
