"""Bind OCR-S selections to the actual decoded image and its sampling position."""

import hashlib
from typing import NamedTuple


class FrameIdentity(NamedTuple):
    source_time: float
    source_frame_index: int | None
    size: tuple[int, int]
    pixels_sha256: str


def identity(frame, rgb=None):
    if rgb is None:
        rgb = frame["original_image"].convert("RGB")
    return FrameIdentity(
        frame["source_time"],
        frame.get("source_frame_index"),
        rgb.size,
        hashlib.sha256(rgb.tobytes()).hexdigest(),
    )


def match(frames, selection):
    """Return unique matching images in selection order and unavailable references."""
    expected = dict.fromkeys(selection)
    eligible_times = {ref.source_time for ref in expected if ref.source_frame_index is not None}
    matched = {}
    for frame in frames:
        if frame["source_time"] not in eligible_times or frame.get("source_frame_index") is None:
            continue
        ref = identity(frame)
        if ref in expected:
            # A repeated identity is ambiguous even when its pixels agree.
            matched[ref] = None if ref in matched else frame["image"]
    images, unavailable = [], []
    for ref in expected:
        image = matched.get(ref)
        if image is None:
            unavailable.append(ref)
        else:
            images.append(image)
    return images, unavailable
