import json

import pytest
from pydicom.dataset import Dataset

from pypet2bids import timing
from pypet2bids.dcm2niix4pet import check_frame_timing
from pypet2bids.update_json_pet_file import update_json_with_dicom_value

F18 = 6586.2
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


# --- Frame Reference Time conventions ------------------------------------------


def test_tave_matches_dicom_example():
    assert timing.tave_offset(300, F18) == pytest.approx(149.605, abs=5e-4)


@pytest.mark.parametrize(
    "manufacturer, duration, expected",
    [
        ("GE", 300, 0.0),
        ("GE MEDICAL SYSTEMS", 300, 0.0),
        ("Philips", 300, 150.0),
        ("Siemens", 60, 30.0),
        ("SIEMENS", 300, 149.605),
        ("UIH", 300, None),
    ],
)
def test_frame_reference_offset(manufacturer, duration, expected):
    got = timing.frame_reference_offset(manufacturer, duration, F18)
    if expected is None:
        assert got is None
    else:
        assert got == pytest.approx(expected, abs=5e-4)


# --- frame timing checks / repair ----------------------------------------------


def test_problems_flags_repeated_starts():
    probs = timing.frame_timing_problems(
        {
            "FrameTimesStart": [0, 0, 0],
            "FrameDuration": [5, 5, 5],
            "FrameReferenceTime": [0, 5, 10],
            "Manufacturer": "GE",
        }
    )
    assert any("repeats" in p for p in probs)


def test_problems_flags_disagreement_with_frt():
    probs = timing.frame_timing_problems(
        {
            "FrameTimesStart": [0, 300, 600],
            "FrameDuration": [300, 300, 300],
            "FrameReferenceTime": [0, 300, 900],
            "Manufacturer": "GE",
        }
    )
    assert any("disagrees" in p for p in probs)


def test_problems_clean_sidecar():
    assert (
        timing.frame_timing_problems(
            {
                "FrameTimesStart": [0, 300, 600],
                "FrameDuration": [300, 300, 300],
                "FrameReferenceTime": [149.605, 449.605, 749.605],
                "Manufacturer": "Siemens",
                "RadionuclideHalfLife": F18,
                "ScanStart": 0,
            }
        )
        == []
    )


def test_check_frame_timing_repairs_ge(tmp_path):
    p = tmp_path / "pet.json"
    p.write_text(
        json.dumps(
            {
                "Manufacturer": "GE",
                "FrameTimesStart": [0, 0, 0, 0],
                "FrameDuration": [5, 5, 10, 10],
                "FrameReferenceTime": [0, 5, 10, 20],
            }
        )
    )
    check_frame_timing(p)
    assert json.loads(p.read_text())["FrameTimesStart"] == [0, 5, 10, 20]


def test_check_frame_timing_leaves_other_vendors(tmp_path):
    p = tmp_path / "pet.json"
    p.write_text(
        json.dumps(
            {
                "Manufacturer": "Philips",
                "FrameTimesStart": [0, 0],
                "FrameDuration": [10, 10],
                "FrameReferenceTime": [5, 15],
            }
        )
    )
    check_frame_timing(p)
    assert json.loads(p.read_text())["FrameTimesStart"] == [0, 0]


def test_check_frame_timing_noop_when_fine(tmp_path):
    p = tmp_path / "pet.json"
    data = {
        "Manufacturer": "GE",
        "FrameTimesStart": [0, 5],
        "FrameDuration": [5, 5],
        "FrameReferenceTime": [0, 5],
    }
    p.write_text(json.dumps(data))
    check_frame_timing(p)
    assert json.loads(p.read_text()) == data
