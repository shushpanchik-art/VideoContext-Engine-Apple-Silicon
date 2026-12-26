"""Sequential timestamp-aware PCM decoding. One owned FFmpeg, bounded reads.

This component is not itself an inference or recording policy. The caller owns
its subprocess in the existing worker scope, chooses the selected track and
verified source interval, and consumes every yielded sample in one order.
Observed source-frame callbacks describe the pre-resample signal, not padding.
"""
from fractions import Fraction
import os
import re
import selectors
import subprocess
import time

_FRAME = re.compile(rb'\bn:(\d+)\s+pts:(-?\d+)\s+pts_time:(\S+).*?\brate:(\d+)\s+nb_samples:(\d+)\b')


def _fraction_expression(value):
    value = Fraction(value)
    return f"({value.numerator}/{value.denominator})"


def command(executable, source, input_map, source_start, duration=None, *, demuxer=None):
    # No seek: a negative container origin or inaccurate demux seek can omit
    # genuine decoded samples. Keep decoded source PTS until the local rebase.
    start = _fraction_expression(source_start)
    args = [str(executable), "-nostdin", "-hide_banner", "-loglevel", "info", "-nostats",
            "-copyts", *(("-protocol_whitelist", "file,pipe", "-f", demuxer) if demuxer else ()),
            "-i", str(source), "-map", input_map, "-vn", "-af",
            f"asettb=1/sr,ashowinfo@source,asetpts=PTS-{start}/TB,"
            "aresample=16000:osf=s16:ochl=mono:async=1:min_comp=0:min_hard_comp=0:first_pts=0,ashowinfo@pcm",
            "-ac", "1", "-ar", "16000"]
    if duration is not None:
        # Existing verified source stream duration, not a size or policy cap.
        args.extend(("-t", f"{float(Fraction(duration)):.9f}"))
    return [*args, "-c:a", "pcm_s16le", "-f", "s16le", "-"]


class SequentialPCM:
    sample_rate = 16000
    sample_width = 2

    def __init__(self, args, *, on_frame, check_cancelled, timeout):
        self.args = list(args)
        self.on_frame = on_frame
        self.check_cancelled = check_cancelled
        self.timeout = timeout
        self._stderr_prefix = bytearray()
        self._next_frame = 0
        self._next_output_frame = 0
        self._output_samples = 0
        self._delivered_samples = 0
        self._output_limit = (round(Fraction(self.args[self.args.index("-t") + 1]) * self.sample_rate)
                              if "-t" in self.args else None)
        self._stdout_eof = False
        self._stderr_eof = False
        self._finished = False

    def __enter__(self):
        self.check_cancelled()
        self.process = subprocess.Popen(self.args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            self.selector = selectors.DefaultSelector()
            self.selector.register(self.process.stdout, selectors.EVENT_READ, "pcm")
            self.selector.register(self.process.stderr, selectors.EVENT_READ, "diagnostic")
        except BaseException:
            if hasattr(self, "selector"):
                self.selector.close()
            self.process.kill()
            self.process.communicate()
            raise
        return self

    def _line(self):
        line = bytes(self._stderr_prefix)
        self._stderr_prefix.clear()
        source = line.startswith(b"[ashowinfo@source ")
        output = line.startswith(b"[ashowinfo@pcm ")
        if not source and not output:
            return
        match = _FRAME.search(line)
        if match is None:
            raise ValueError("Observed audio frame has no usable timestamp or sample count")
        n, pts, _, rate, count = match.groups()
        n, pts, rate, count = int(n), int(pts), int(rate), int(count)
        if rate <= 0 or count <= 0:
            raise ValueError("Observed audio frame size differs")
        if source:
            if n != self._next_frame:
                raise ValueError("Observed source frame order differs")
            self._next_frame += 1
            # Explicit asettb=1/sr keeps exact decoded sample ticks; the
            # measured source time base gives quantization uncertainty.
            self.on_frame((pts, rate, count))
        else:
            # The raw output pipe has no PTS. Verify the actual final 16k
            # mono PCM frame clock before interpreting any cursor as time.
            if (n != self._next_output_frame or rate != self.sample_rate
                    or pts != self._output_samples):
                raise ValueError("PCM output is not contiguous on the selected presentation clock")
            self._next_output_frame += 1
            self._output_samples += count

    def _stderr(self):
        chunk = os.read(self.process.stderr.fileno(), 65536)
        if not chunk:
            if self._stderr_prefix:
                self._line()
            self.selector.unregister(self.process.stderr)
            self._stderr_eof = True
            return
        # Keep only the prefix carrying ashowinfo fields. Other diagnostic or
        # metadata lines need not be retained, even when very long.
        parts = chunk.split(b"\n")
        for i, part in enumerate(parts):
            available = 8192 - len(self._stderr_prefix)
            self._stderr_prefix.extend(part[:available])
            if i < len(parts) - 1:
                self._line()

    def _wait(self, deadline):
        self.check_cancelled()
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise subprocess.TimeoutExpired(self.args, self.timeout)
        return self.selector.select(0.1 if remaining is None else min(remaining, 0.1))

    def read_samples(self, count):
        if type(count) is not int or count < 0:
            raise ValueError("Invalid sample count")
        limit = count * self.sample_width
        out = bytearray()
        deadline = None if self.timeout is None else time.monotonic() + self.timeout
        while len(out) < limit and not self._stdout_eof:
            for key, _ in self._wait(deadline):
                if key.data == "diagnostic":
                    self._stderr()
                elif len(out) < limit:
                    chunk = os.read(self.process.stdout.fileno(), min(65536, limit - len(out)))
                    if chunk:
                        out.extend(chunk)
                    else:
                        self.selector.unregister(self.process.stdout)
                        self._stdout_eof = True
        # A pre-resample observation precedes the corresponding output in the
        # child. Drain all currently available diagnostic bytes before returning.
        while True:
            ready = [k for k, _ in self.selector.select(0) if k.data == "diagnostic"]
            if not ready:
                break
            self.check_cancelled()
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(self.args, self.timeout)
            for _ in ready:
                self._stderr()
        if len(out) % self.sample_width:
            raise ValueError("Incomplete PCM sample at decoder end")
        self._delivered_samples += len(out) // self.sample_width
        if self._delivered_samples > self._output_samples:
            raise ValueError("PCM bytes lack actual output timestamp evidence")
        self.check_cancelled()
        return bytes(out)

    def finish(self):
        if self._finished:
            return
        if self.read_samples(1):
            raise ValueError("PCM stream still has unconsumed samples")
        deadline = None if self.timeout is None else time.monotonic() + self.timeout
        while not self._stderr_eof:
            for key, _ in self._wait(deadline):
                if key.data == "diagnostic":
                    self._stderr()
        while self.process.poll() is None:
            self.check_cancelled()
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(self.args, self.timeout)
            try:
                self.process.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                continue
        self.check_cancelled()
        if self.process.returncode != 0:
            raise RuntimeError(f"Audio decoder exited with status {self.process.returncode}")
        expected = self._output_samples if self._output_limit is None else min(self._output_samples, self._output_limit)
        if self._delivered_samples != expected:
            raise ValueError("PCM byte count differs from actual output presentation witness")
        self._finished = True

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait()
        finally:
            self.selector.close()
            self.process.stdout.close()
            self.process.stderr.close()


def packet_duration(executable, source, selector, start_pts, source_tick, *, timeout, check_cancelled, demuxer=None):
    """Verify selected terminal presented packet endpoint, bounded metadata I/O.

    Missing/ambiguous packet spans return None; caller may decode to actual EOF.
    The existing metadata timeout is not an audio duration cap.
    """
    args = [str(executable), "-v", "error",
            *(("-protocol_whitelist", "file", "-f", demuxer) if demuxer else ()),
            "-select_streams", selector, "-show_entries", "packet=pts,duration,flags:packet_side_data=discard_padding",
            "-of", "compact=p=1:nk=0", str(source)]
    check_cancelled()
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        deadline = time.monotonic() + timeout
        line = bytearray()
        invalid = False
        last_pts = endpoint = None
        with selectors.DefaultSelector() as poll:
            poll.register(process.stdout, selectors.EVENT_READ)
            try:
                while True:
                    check_cancelled()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(args, timeout)
                    if not poll.select(min(remaining, 0.1)):
                        continue
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        if line.strip():
                            invalid = True  # no terminal line boundary
                        break
                    pieces = chunk.split(b"\n")
                    for i, piece in enumerate(pieces):
                        available = 8192 - len(line)
                        line.extend(piece[:available])
                        if len(piece) > available:
                            invalid = True
                        if i == len(pieces) - 1:
                            continue
                        parts = bytes(line).strip().split(b"|")
                        line.clear()
                        if not parts or parts == [b""]:
                            continue
                        fields = {key.rsplit(b":", 1)[-1]: value for key, value in
                                  (part.split(b"=", 1) for part in parts[1:] if b"=" in part)}
                        if fields.get(b"discard_padding", b"0") != b"0":
                            # Decoder applies codec discard padding in sample
                            # units. A packet span alone cannot prove its end.
                            invalid = True
                        if parts[0] != b"packet" or b"flags" not in fields:
                            invalid = True
                            continue
                        if b"D" in fields[b"flags"]:
                            continue
                        try:
                            pts, span = int(fields[b"pts"]), int(fields[b"duration"])
                        except (KeyError, ValueError):
                            invalid = True
                            continue
                        if span <= 0 or (last_pts is not None and pts < last_pts):
                            invalid = True
                            continue
                        candidate = pts + span
                        if last_pts == pts and endpoint != candidate:
                            invalid = True
                        last_pts, endpoint = pts, candidate
                while process.poll() is None:
                    check_cancelled()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(args, timeout)
                    try:
                        process.wait(timeout=min(remaining, 0.1))
                    except subprocess.TimeoutExpired:
                        continue
                check_cancelled()
                if process.returncode or invalid or endpoint is None or endpoint <= start_pts:
                    return None
                return Fraction(endpoint - start_pts) * Fraction(source_tick)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()


def first_decoded_pts(executable, source, selector, *, timeout, demuxer=None):
    """Observe the first actual decoded frame when a selected stream has no start_pts.

    This is a short metadata probe; it never declares missing timestamps zero.
    """
    args = [str(executable), "-v", "error",
            *(("-protocol_whitelist", "file", "-f", demuxer) if demuxer else ()),
            "-select_streams", selector, "-show_frames", "-show_entries", "frame=pts,nb_samples",
            "-of", "compact=p=1:nk=0", str(source)]
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        deadline = time.monotonic() + timeout
        buffer = b""
        with selectors.DefaultSelector() as poll:
            poll.register(process.stdout, selectors.EVENT_READ)
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(args, timeout)
                    if not poll.select(min(remaining, 0.1)):
                        continue
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        return None
                    buffer += chunk
                    if len(buffer)>65536 and b"\n" not in buffer:
                        return None
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        if not line.startswith(b"frame|"):
                            continue
                        fields = dict(part.split(b"=", 1) for part in line.split(b"|")[1:] if b"=" in part)
                        try:
                            pts, samples = int(fields[b"pts"]), int(fields[b"nb_samples"])
                        except (KeyError, ValueError):
                            return None
                        return pts if samples > 0 else None
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
