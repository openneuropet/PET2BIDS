"""PET timing helpers: InjectionStart from the DICOM header.

Background
----------
* BIDS defines ``InjectionStart`` as DICOM Radiopharmaceutical Start Time
  (0018,1072) expressed relative to ``TimeZero``. When ``TimeZero`` is the
  Series Time (the scan reference), injection usually happened *before* it, so
  InjectionStart is negative. In 331 static/whole-body series from the NCI
  Imaging Data Commons (v25), Series Time was a median of 65.6 min after
  injection.
"""

from __future__ import annotations


__all__ = [
    "dicom_time_to_seconds",
    "injection_start_seconds",
    "is_dynamic",
]

_HALF_DAY = 43200.0
_DAY = 86400.0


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


def is_dynamic(sidecar, dicom_header=None) -> bool:
    """True if the series has more than one time frame.

    Uses the number of frames in the sidecar's FrameDuration (or
    FrameTimesStart), falling back to DICOM Number of Time Slices (0054,0101)
    and Series Type (0054,1000). A single-frame series, including a multi-bed
    whole-body scan, counts as static.
    """
    for key in ("FrameDuration", "FrameTimesStart"):
        value = sidecar.get(key) if sidecar is not None else None
        if isinstance(value, (list, tuple)):
            return len(value) > 1
    if dicom_header is not None:
        slices = dicom_header.get("NumberOfTimeSlices")
        try:
            if slices is not None:
                return int(slices) > 1
        except (TypeError, ValueError):
            pass
        series_type = dicom_header.get("SeriesType")
        if series_type:
            first = (
                series_type[0]
                if not isinstance(series_type, str)
                else series_type.split("\\")[0]
            )
            return str(first).strip().upper() == "DYNAMIC"
    return False
