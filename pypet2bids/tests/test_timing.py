import json

import pytest
from pydicom.dataset import Dataset

from pypet2bids import timing
from pypet2bids.update_json_pet_file import update_json_with_dicom_value

MISSING_INJECTION = {"InjectionStart": {"key": False, "value": False}}


def _header(**rp):
    ds = Dataset()
    item = Dataset()
    for k, v in rp.items():
        setattr(item, k, v)
    ds.RadiopharmaceuticalInformationSequence = [item]
    return ds


# --- dicom_time_to_seconds -------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        ("070200", 25320.0),
        ("070200.500000", 25320.5),
        ("07:02:00", 25320.0),
        ("20240101070200.000000", 25320.0),
        ("20240101070200+0100", 25320.0),
        ("0702", 25320.0),
        ("", None),
        (None, None),
    ],
)
def test_dicom_time_to_seconds(value, expected):
    assert timing.dicom_time_to_seconds(value) == expected


# --- InjectionStart ----------------------------------------------------------


def test_injection_start_static_scan_is_negative():
    # Public IDC Siemens series: injection 07:02:00, Series Time 08:43:41
    hdr = _header(RadiopharmaceuticalStartTime="070200.000000")
    assert timing.injection_start_seconds(hdr, "08:43:41") == -6101.0


def test_injection_start_prefers_datetime():
    hdr = _header(
        RadiopharmaceuticalStartTime="070000",
        RadiopharmaceuticalStartDateTime="20240101070200",
    )
    assert timing.injection_start_seconds(hdr, "08:43:41") == -6101.0


def test_injection_start_across_midnight():
    hdr = _header(RadiopharmaceuticalStartTime="233000")
    assert timing.injection_start_seconds(hdr, "00:30:00") == -3600.0


def test_injection_start_missing_returns_none():
    assert timing.injection_start_seconds(Dataset(), "08:43:41") is None
    assert timing.injection_start_seconds(_header(), "08:43:41") is None


def test_sidecar_injection_start_from_dicom(tmp_path):
    p = tmp_path / "sidecar.json"
    p.write_text(json.dumps({"TimeZero": "14:25:30"}))
    hdr = _header(RadiopharmaceuticalStartTime="124900")
    update_json_with_dicom_value(p, MISSING_INJECTION, hdr)
    assert json.loads(p.read_text())["InjectionStart"] == -5790.0


def test_sidecar_injection_start_warns_about_source(tmp_path, monkeypatch):
    # The derived value must be visible in default runs, and must say that
    # (0018,1072) may be the dose-measurement time rather than the injection.
    from pypet2bids import update_json_pet_file

    messages = []
    monkeypatch.setattr(
        update_json_pet_file.logger,
        "warning",
        lambda msg, *a, **k: messages.append(msg),
    )
    p = tmp_path / "sidecar.json"
    p.write_text(json.dumps({"TimeZero": "14:25:30"}))
    hdr = _header(RadiopharmaceuticalStartTime="124900")
    update_json_with_dicom_value(p, MISSING_INJECTION, hdr)
    assert any("(0018,1072)" in m and "dose-measurement" in m for m in messages)


def test_sidecar_injection_start_relative_to_new_time_zero(tmp_path):
    # TimeZero is filled from SeriesTime in the same call
    p = tmp_path / "sidecar.json"
    p.write_text(json.dumps({"SeriesTime": "08:43:41.000000"}))
    hdr = _header(RadiopharmaceuticalStartTime="070200")
    missing = {"TimeZero": {"key": False, "value": False}, **MISSING_INJECTION}
    update_json_with_dicom_value(p, missing, hdr)
    out = json.loads(p.read_text())
    assert out["TimeZero"] == "08:43:41"
    assert out["InjectionStart"] == -6101.0


def test_sidecar_injection_start_not_fabricated(tmp_path):
    p = tmp_path / "sidecar.json"
    p.write_text(json.dumps({"TimeZero": "14:25:30"}))
    update_json_with_dicom_value(p, MISSING_INJECTION, Dataset())
    assert "InjectionStart" not in json.loads(p.read_text())


def test_sidecar_injection_start_user_value_wins(tmp_path):
    p = tmp_path / "sidecar.json"
    p.write_text(json.dumps({"TimeZero": "14:25:30"}))
    hdr = _header(RadiopharmaceuticalStartTime="124900")
    update_json_with_dicom_value(p, MISSING_INJECTION, hdr, InjectionStart=0)
    assert "InjectionStart" not in json.loads(
        p.read_text()
    )  # applied later from kwargs


# --- static vs dynamic ---------------------------------------------------------


def test_is_dynamic_from_sidecar_frames():
    assert timing.is_dynamic({"FrameDuration": [60, 60, 120]})
    assert not timing.is_dynamic({"FrameDuration": [1200]})
    assert not timing.is_dynamic({})


def test_is_dynamic_falls_back_to_dicom():
    ds = Dataset()
    ds.NumberOfTimeSlices = 26
    assert timing.is_dynamic({}, ds)
    ds = Dataset()
    ds.SeriesType = ["DYNAMIC", "IMAGE"]
    assert timing.is_dynamic({}, ds)
    ds = Dataset()
    ds.SeriesType = ["WHOLE BODY", "IMAGE"]
    assert not timing.is_dynamic({}, ds)


def test_sidecar_dynamic_keeps_zero(tmp_path):
    p = tmp_path / "sidecar.json"
    p.write_text(json.dumps({"TimeZero": "10:00:00", "FrameDuration": [60, 60, 120]}))
    hdr = _header(RadiopharmaceuticalStartTime="095950")
    update_json_with_dicom_value(p, MISSING_INJECTION, hdr)
    assert json.loads(p.read_text())["InjectionStart"] == 0


def test_sidecar_dynamic_zero_without_dicom_time(tmp_path):
    p = tmp_path / "sidecar.json"
    p.write_text(json.dumps({"TimeZero": "10:00:00", "FrameDuration": [60, 60]}))
    update_json_with_dicom_value(p, MISSING_INJECTION, Dataset())
    assert json.loads(p.read_text())["InjectionStart"] == 0


def test_sidecar_dynamic_warns_when_dicom_disagrees(tmp_path, monkeypatch):
    from pypet2bids import update_json_pet_file

    messages = []
    monkeypatch.setattr(
        update_json_pet_file.logger,
        "warning",
        lambda msg, *a, **k: messages.append(msg),
    )
    p = tmp_path / "sidecar.json"
    p.write_text(json.dumps({"TimeZero": "10:00:00", "FrameDuration": [60, 60]}))
    hdr = _header(RadiopharmaceuticalStartTime="093000")
    update_json_with_dicom_value(p, MISSING_INJECTION, hdr)
    assert json.loads(p.read_text())["InjectionStart"] == 0
    assert any("dynamic" in m and "-1800" in m for m in messages)


def test_sidecar_static_frame_uses_dicom(tmp_path):
    p = tmp_path / "sidecar.json"
    p.write_text(json.dumps({"TimeZero": "14:25:30", "FrameDuration": [1200]}))
    hdr = _header(RadiopharmaceuticalStartTime="124900")
    update_json_with_dicom_value(p, MISSING_INJECTION, hdr)
    assert json.loads(p.read_text())["InjectionStart"] == -5790.0
