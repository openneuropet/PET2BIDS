"""PET timing helpers: injection time, Frame Reference Time conventions, and
consistency checks for FrameTimesStart.

Background
----------
* BIDS defines ``InjectionStart`` as DICOM Radiopharmaceutical Start Time
  (0018,1072) expressed relative to ``TimeZero``. When ``TimeZero`` is the
  Series Time (the scan reference), injection usually happened *before* it, so
  InjectionStart is negative. In 331 static/whole-body series from the NCI
  Imaging Data Commons (v25), Series Time was a median of 65.6 min after
  injection.
* Frame Reference Time (0054,1300) is "implementation dependent" (DICOM PS3.3
  C.8.9.4.1.5). In a survey of 428 IDC series, GE wrote the frame start,
  Philips the arithmetic midpoint, and Siemens the midpoint for frames up to
  90 s and the DICOM "Tave" for frames of 120 s or more.
"""

from __future__ import annotations

import math
from typing import Sequence

__all__ = [
    "dicom_time_to_seconds",
    "frame_reference_offset",
    "frame_starts_from_reference_times",
    "frame_timing_problems",
    "injection_start_seconds",
    "tave_offset",
]

_HALF_DAY = 43200.0
_DAY = 86400.0
# Siemens switches from midpoint to Tave somewhere between 90 s and 120 s frames.
SIEMENS_TAVE_MIN_DURATION = 100.0


def dicom_time_to_seconds(value) -> float | None:
    """DICOM TM ('HHMMSS.FFFFFF'), the time part of a DT, or 'HH:MM:SS[.f]'
    -> seconds since midnight. Returns None when it can't be parsed."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if ":" in s:
        parts = s.split(":")
        try:
            h, m = int(parts[0]), int(parts[1])
            sec = float(parts[2]) if len(parts) > 2 else 0.0
        except ValueError:
            return None
        return h * 3600 + m * 60 + sec
    if len(s) > 13 and s[:8].isdigit():  # DT: YYYYMMDDHHMMSS...
        s = s[8:]
    for sep in "+-":  # strip a UTC offset, if any
        if sep in s[1:]:
            s = s[: s.index(sep, 1)]
    whole, _, frac = s.partition(".")
    if not whole.isdigit():
        return None
    whole = whole.ljust(6, "0") if len(whole) in (2, 4) else whole.zfill(6)
    h, m, sec = int(whole[:2]), int(whole[2:4]), int(whole[4:6])
    return h * 3600 + m * 60 + sec + (float("0." + frac) if frac else 0.0)


def _radiopharmaceutical_item(dicom_header):
    seq = getattr(dicom_header, "RadiopharmaceuticalInformationSequence", None)
    if seq:
        return seq[0]
    return None


def injection_start_seconds(dicom_header, time_zero) -> float | None:
    """Injection time relative to TimeZero, in seconds (negative when the
    injection came first). Uses RadiopharmaceuticalStartDateTime, falling back to
    RadiopharmaceuticalStartTime. Returns None if either time is unavailable.

    The injection is assumed to lie within 12 h of TimeZero, which handles scans
    that cross midnight without needing dates.
    """
    item = _radiopharmaceutical_item(dicom_header)
    if item is None:
        return None
    inj = dicom_time_to_seconds(item.get("RadiopharmaceuticalStartDateTime"))
    if inj is None:
        inj = dicom_time_to_seconds(item.get("RadiopharmaceuticalStartTime"))
    tz = dicom_time_to_seconds(time_zero)
    if inj is None or tz is None:
        return None
    diff = (inj - tz + _HALF_DAY) % _DAY - _HALF_DAY
    return round(diff, 3)


def tave_offset(duration: float, half_life: float) -> float:
    """DICOM PS3.3 C.8.9.4.1.5, Example 2: time after frame start at which the
    activity of a decaying source equals its frame average,
    Tave = (1/lambda) * ln(lambda*T / (1 - exp(-lambda*T)))."""
    if duration <= 0:
        return 0.0
    lam = math.log(2) / half_life
    x = lam * duration
    if x < 1e-9:
        return duration / 2
    return math.log(x / -math.expm1(-x)) / lam


def frame_reference_offset(
    manufacturer: str | None, duration: float, half_life: float | None
) -> float | None:
    """Offset of Frame Reference Time from the frame start, by vendor.
    Returns None for vendors whose convention hasn't been established."""
    m = (manufacturer or "").upper()
    if m.startswith("GE"):
        return 0.0
    if m.startswith("PHILIPS"):
        return duration / 2
    if m.startswith("SIEMENS"):
        if duration < SIEMENS_TAVE_MIN_DURATION or not half_life:
            return duration / 2
        return tave_offset(duration, half_life)
    return None


def frame_starts_from_reference_times(
    frame_reference_times: Sequence[float],
    durations: Sequence[float],
    manufacturer: str | None,
    half_life: float | None,
) -> list | None:
    """Frame start times (s) from FrameReferenceTime (s) using the vendor rule,
    or None if the vendor rule is unknown."""
    starts = []
    for frt, dur in zip(frame_reference_times, durations):
        off = frame_reference_offset(manufacturer, float(dur), half_life)
        if off is None:
            return None
        starts.append(round(float(frt) - off, 3))
    return starts


def frame_timing_problems(sidecar: dict, tolerance: float = 1.5) -> list:
    """Return human-readable problems with frame timing in a PET sidecar."""
    problems = []
    fts = sidecar.get("FrameTimesStart")
    dur = sidecar.get("FrameDuration")
    frt = sidecar.get("FrameReferenceTime")
    if isinstance(fts, list) and len(fts) > 1:
        if len(set(fts)) < len(fts):
            problems.append(
                "FrameTimesStart repeats values across frames "
                f"({len(fts) - len(set(fts))} duplicates); frames cannot share a start time"
            )
        if isinstance(dur, list) and len(dur) == len(fts):
            overlaps = [
                i
                for i in range(len(fts) - 1)
                if fts[i] + dur[i] > fts[i + 1] + tolerance
            ]
            if overlaps:
                problems.append(
                    f"FrameTimesStart + FrameDuration overlaps the next frame at {len(overlaps)} frame(s)"
                )
    if (
        isinstance(fts, list)
        and isinstance(frt, list)
        and isinstance(dur, list)
        and len(fts) == len(frt) == len(dur)
        and len(set(fts)) == len(fts)
    ):
        expected = frame_starts_from_reference_times(
            frt, dur, sidecar.get("Manufacturer"), sidecar.get("RadionuclideHalfLife")
        )
        if expected is not None:
            shifts = [a - b for a, b in zip(fts, expected)]
            if max(shifts) - min(shifts) > tolerance:
                problems.append(
                    "FrameTimesStart disagrees with FrameReferenceTime under the "
                    f"{sidecar.get('Manufacturer')} convention (spread {max(shifts) - min(shifts):.1f} s)"
                )
    scan_start = sidecar.get("ScanStart")
    if (
        isinstance(fts, list)
        and fts
        and isinstance(scan_start, (int, float))
        and fts[0] < scan_start - tolerance
    ):
        problems.append(
            f"first FrameTimesStart ({fts[0]} s) is before ScanStart ({scan_start} s)"
        )
    return problems
