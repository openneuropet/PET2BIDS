#!/usr/bin/env python3

from pathlib import Path
from os.path import join
from os import listdir
import json
import math
from numbers import Real
from json_maj.main import JsonMAJ, load_json_or_dict
import re
from dateutil import parser
import argparse
import pydicom
import datetime
from typing import Union
from pandas import Timestamp

try:
    import helper_functions
    import timing

    # The import of is_pet is deferred to get_metadata_from_spreadsheet() to
    # prevent circular import
    # import is_pet
    import pet_metadata as metadata
except ModuleNotFoundError:
    import pypet2bids.helper_functions as helper_functions
    import pypet2bids.timing as timing

    # The import of is_pet is deferred to get_metadata_from_spreadsheet() to
    # prevent circular import
    # import pypet2bids.is_pet as is_pet
    import pypet2bids.pet_metadata as metadata

# import logging
logger = helper_functions.logger("pypet2bids")

# create a dictionary to house the PET metadata files
metadata_dictionaries = {
    "blood_metadata": metadata.blood_metadata,
    "dicom2bids": metadata.dicom2bids,
    "PET_reconstruction_methods": metadata.PET_reconstruction_methods,
    "schema": metadata.schema,
    "PET_metadata": metadata.PET_metadata,
}


def check_json(
    path_to_json,
    items_to_check=None,
    silent=False,
    spreadsheet_metadata={},
    mandatory=True,
    recommended=True,
    logger_name="pypet2bids",
    **additional_arguments,
):
    """
    This method opens a json and checks to see if a set of mandatory values is present within that json, optionally it
    also checks for recommended key value pairs. Missing fields are reported using BIDS-specific log levels.

    :param spreadsheet_metadata:
    :type spreadsheet_metadata:
    :param path_to_json: path to a json file e.g. a BIDS sidecar file created after running dcm2niix
    :param items_to_check: a dictionary with items to check for within that json. If None is supplied defaults to the
           PET_metadata imported from pet_metadata.PET_metadata
    :param silent: suppress BIDS validation messages when set to True
    :return: dictionary of items existence and value state, if key is True/False there exists/(does not exist) a
            corresponding entry in the json the same can be said of value
    """

    logger = helper_functions.logger(logger_name)

    # check if path exists
    path_to_json = Path(path_to_json)
    if not path_to_json.exists():
        raise FileNotFoundError(path_to_json)

    # check for default argument for dictionary of items to check
    if items_to_check is None:
        items_to_check = metadata_dictionaries["PET_metadata"]
        # remove blood tsv data from items to check
        if items_to_check.get("blood_recording_fields", None):
            items_to_check.pop("blood_recording_fields")

    # open the json
    with open(path_to_json, "r") as in_file:
        json_to_check = json.load(in_file)

    # initialize warning colors and warning storage dictionary
    storage = {}
    flattened_spreadsheet_metadata = {}
    flattened_spreadsheet_metadata.update(spreadsheet_metadata.get("nifti_json", {}))
    flattened_spreadsheet_metadata.update(spreadsheet_metadata.get("blood_json", {}))
    flattened_spreadsheet_metadata.update(spreadsheet_metadata.get("blood_tsv", {}))

    if mandatory:
        for item in items_to_check["mandatory"]:
            all_good = False
            if (
                item in json_to_check.keys()
                and (
                    json_to_check.get(item, None) is not None
                    and json_to_check.get(item) != ""
                )
                or item in additional_arguments
                or item in flattened_spreadsheet_metadata.keys()
            ):
                # this json has both the key and a non-blank value do nothing
                all_good = True
                pass
            elif item in json_to_check.keys() and (
                json_to_check.get(item, None) is None
                or json_to_check.get(item, None) == ""
            ):
                if not silent:
                    logger.error(
                        f"{item} present but has null value.",
                        extra={
                            "display_levelname": helper_functions.BIDS_INVALID_LABEL
                        },
                    )
                storage[item] = {"key": True, "value": False}
            elif not all_good:
                if not silent:
                    logger.error(
                        f"{item} is not present in {path_to_json}. This will have to be "
                        "corrected post conversion.",
                        extra={
                            "display_levelname": helper_functions.BIDS_INVALID_LABEL
                        },
                    )
                storage[item] = {"key": False, "value": False}

    if recommended:
        for item in items_to_check["recommended"]:
            all_good = False
            if (
                item in json_to_check.keys()
                and (
                    json_to_check.get(item, None) is not None
                    and json_to_check.get(item) != ""
                )
                or item in additional_arguments
                or item in flattened_spreadsheet_metadata.keys()
            ):
                # this json has both the key and a non-blank value do nothing
                all_good = True
                pass
            elif item in json_to_check.keys() and (
                json_to_check.get(item, None) is None
                or json_to_check.get(item, None) == ""
            ):
                if not silent:
                    logger.log(
                        helper_functions.BIDS_RECOMMENDED,
                        f"{item} present but has null value.",
                    )
                storage[item] = {"key": True, "value": False}
            elif not all_good:
                if not silent:
                    logger.log(
                        helper_functions.BIDS_RECOMMENDED,
                        f"{item} is recommended but not present in {path_to_json}",
                    )
                storage[item] = {"key": False, "value": False}

    return storage


def update_json_with_dicom_value(
    path_to_json,
    missing_values,
    dicom_header,
    dicom2bids_json=None,
    silent=True,
    ezbids=False,
    **additional_arguments,
):
    """
    We go through all the missing values or keys that we find in the sidecar json and attempt to extract those
    missing entities from the dicom source. This function relies on many heuristics a.k.a. many unique conditionals and
    simply is what it is, hate the game not the player.

    :param path_to_json: path to the sidecar json to check
    :param missing_values: dictionary output from check_json indicating missing fields and/or values
    :param dicom_header: the dicom or dicoms that may contain information not picked up by dcm2niix
    :param dicom2bids_json: a json file that maps dicom header entities to their corresponding BIDS entities
    :param silent: run silently without error, status, or warning messages
    :param ezbids: boolean to supply additional data that ezbids or other software requires, defaults to false. When
        true the sidecar json will be updated with AcquisitionDate, AcquisitionTime, and AcquisitionDateTime
    :return: a dictionary of successfully updated (written to the json file) fields and values
    """

    if silent:
        logger.disabled = True

    json_sidecar_path = Path(path_to_json)
    if not json_sidecar_path.exists():
        with open(path_to_json, "w") as outfile:
            json.dump({}, outfile)

    # load the sidecar json
    sidecar_json = load_json_or_dict(str(path_to_json))

    # purely to clean up the generated read the docs page from sphinx, otherwise the entire json appears in the
    # read the docs page.
    if dicom2bids_json is None:
        dicom2bids_json = metadata_dictionaries["dicom2bids"]

    # Units gets written as Unit in older versions of dcm2niix here we check for missing Units and present Unit entity
    units = missing_values.get("Units", None)
    if units:
        try:
            # Units is missing, check to see if Unit is present
            if sidecar_json.get("Unit", None):
                temp = JsonMAJ(
                    path_to_json, {"Units": sidecar_json.get("Unit")}, bids_null=True
                )
                temp.remove("Unit")
            else:  # we source the Units value from the dicom header and update the json
                JsonMAJ(path_to_json, {"Units": dicom_header.Units}, bids_null=True)
        except AttributeError:
            logger.error(
                f"Dicom is missing Unit(s) field, are you sure this is a PET dicom?"
            )
    # pair up dicom fields with bids sidecar json field, we do this in a separate json file
    # it's loaded when this script is run and stored in metadata dictionaries
    dcmfields = dicom2bids_json["dcmfields"]
    jsonfields = dicom2bids_json["jsonfields"]

    regex_cases = ["ReconstructionMethod", "ConvolutionKernel"]

    # strip excess characters from dcmfields
    dcmfields = [re.sub("[^0-9a-zA-Z]+", "", field) for field in dcmfields]
    paired_fields = {}
    for index, field in enumerate(jsonfields):
        paired_fields[field] = dcmfields[index]

    logger.info("Attempting to locate missing BIDS fields in dicom header")
    # go through missing fields and reach into dicom to pull out values
    # TODO: Pass path_to_json directly once json-maj supports pathlib.Path inputs.
    json_updater = JsonMAJ(json_path=str(path_to_json), bids_null=True)
    for key, value in paired_fields.items():
        missing_bids_field = missing_values.get(key, None)
        # if field is missing look into dicom
        if missing_bids_field and key not in additional_arguments:
            # there are a few special cases that require regex splitting of the dicom entries
            # into several bids sidecar entities
            try:
                dicom_field = getattr(dicom_header, value)
                logger.info(f"FOUND {value} corresponding to BIDS {key}: {dicom_field}")
            except AttributeError:
                dicom_field = None
                logger.info(
                    f"NOT FOUND {value} corresponding to BIDS {key} in dicom header."
                )

            if dicom_field and value in regex_cases:
                # if it exists get rid of it, we don't want no part of it.
                if sidecar_json.get("ReconMethodName", None):
                    json_updater.remove("ReconstructionMethod")
                if dicom_header.get("ReconstructionMethod", None):
                    reconstruction_method = dicom_header.ReconstructionMethod
                    json_updater.remove("ReconstructionMethod")
                    reconstruction_method = helper_functions.get_recon_method(
                        reconstruction_method
                    )

                    json_updater.update(reconstruction_method)

            elif dicom_field:
                # update json
                json_updater.update({key: dicom_field})

    # Additional Heuristics are included below

    # See if time zero is missing in json or additional args
    if missing_values.get("TimeZero", None):
        if (
            missing_values.get("TimeZero")["key"] is False
            or missing_values.get("TimeZero")["value"] is False
        ):
            sidecar_series_time = sidecar_json.get("SeriesTime")
            dicom_series_time = dicom_header.get("SeriesTime")
            if sidecar_series_time:
                time_zero = datetime.time.fromisoformat(str(sidecar_series_time))
            elif dicom_series_time:
                time_zero = pydicom.valuerep.TM(dicom_series_time)
            else:
                raise ValueError(
                    f"Unable to determine TimeZero for {path_to_json}: SeriesTime "
                    "is missing from both the dcm2niix sidecar and DICOM header"
                )

            json_updater.update({"TimeZero": time_zero.strftime("%H:%M:%S")})
            json_updater.remove("AcquisitionTime")
            if json_updater.get("ScanStart") is None:
                json_updater.update({"ScanStart": 0})
        else:
            pass

    if missing_values.get("ScanStart", None):
        if (
            missing_values.get("ScanStart")["key"] is False
            or missing_values.get("ScanStart")["value"] is False
        ):
            json_updater.update({"ScanStart": 0})
    if missing_values.get("InjectionStart", None) and "InjectionStart" not in additional_arguments:
        if (
            missing_values.get("InjectionStart")["key"] is False
            or missing_values.get("InjectionStart")["value"] is False
        ):
            time_zero = additional_arguments.get("TimeZero") or json_updater.get(
                "TimeZero"
            )
            injection_start = timing.injection_start_seconds(dicom_header, time_zero)
            if timing.is_dynamic(json_updater, dicom_header):
                # Dynamic: unchanged behaviour. Scanning normally starts at
                # injection and TimeZero is set there, so InjectionStart = 0.
                json_updater.update({"InjectionStart": 0})
                if injection_start is not None and abs(injection_start) > 60:
                    logger.warning(
                        f"InjectionStart set to 0 (dynamic scan), but DICOM "
                        f"Radiopharmaceutical Start Time (0018,1072) is "
                        f"{injection_start} s from TimeZero {time_zero}. If the "
                        "injection did not happen at TimeZero, supply "
                        "--kwargs InjectionStart=<seconds relative to TimeZero>."
                    )
            elif injection_start is not None:
                # Static: BIDS InjectionStart is (0018,1072) relative to TimeZero.
                # TimeZero is usually Series Time, typically about an hour after
                # injection for static scans, so the value is negative. A
                # placeholder 0 would erase time since injection (needed for SUV).
                json_updater.update({"InjectionStart": injection_start})
                # At some sites (0018,1072) holds the dose-calibrator measurement
                # time, ~30 s to 5 min before the actual injection.
                logger.warning(
                    f"InjectionStart set to {injection_start} s from DICOM "
                    f"Radiopharmaceutical Start Time (0018,1072) relative to TimeZero "
                    f"{time_zero}. At some sites this tag holds the dose-measurement "
                    "time, typically 30 s to 5 min before the actual injection. If you "
                    "know the true injection time, supply it with "
                    "--kwargs InjectionStart=<seconds relative to TimeZero>."
                )
            else:
                logger.error(
                    f"InjectionStart could not be determined for {path_to_json}: no "
                    "Radiopharmaceutical Start Time in the DICOM or no TimeZero. "
                    "Supply it with --kwargs InjectionStart=<seconds relative to TimeZero>.",
                    extra={"display_levelname": helper_functions.BIDS_INVALID_LABEL},
                )

    # check to see if units are BQML
    json_updater = JsonMAJ(str(path_to_json), bids_null=True)
    if json_updater.get("Units") == "BQML":
        json_updater.update({"Units": "Bq/mL"})

    # Add radionuclide to json
    Radionuclide = get_radionuclide(dicom_header)
    if Radionuclide and not json_updater.get("TracerRadionuclide"):
        json_updater.update({"TracerRadionuclide": Radionuclide})

    # remove scandate if it exists
    json_updater.remove("ScanDate")

    # lastly if ezbids is true update the sidecar with acquisition data
    if ezbids:
        dicom_acquisition_date = dicom_header.get("AcquisitionDate")
        dicom_acquisition_time = dicom_header.get("AcquisitionTime")
        if dicom_acquisition_date and dicom_acquisition_time:
            acquisition_date = pydicom.valuerep.DA(dicom_acquisition_date)
            acquisition_time = pydicom.valuerep.TM(dicom_acquisition_time)
            acquisition_datetime = datetime.datetime.combine(
                acquisition_date, acquisition_time
            )
            acquisition_date = acquisition_date.isoformat()
            acquisition_time = acquisition_time.isoformat()
            acquisition_datetime = acquisition_datetime.isoformat()
        else:
            acquisition_date = "0000-00-00"
            acquisition_time = "00:00:00"
            acquisition_datetime = "0000-00-00T00:00:00"
        json_updater.update(
            {
                "AcquisitionDate": acquisition_date,
                "AcquisitionTime": acquisition_time,
                "AcquisitionDateTime": acquisition_datetime,
            }
        )

    # after updating raise warnings to user if values in json don't match values in dicom headers, only warn!
    updated_values = json.load(open(path_to_json, "r"))
    for key, value in paired_fields.items():
        try:
            json_field = updated_values.get(key)
            dicom_field = dicom_header.__getattr__(key)
            if json_field != dicom_field:
                logger.info(
                    f"WARNING!!!! JSON Field {key} with value {json_field} does not match dicom value "
                    f"of {dicom_field}"
                )
        except AttributeError:
            pass


def update_json_with_dicom_value_cli():
    """
    Command line interface for update_json_with_dicom_value, updates a PET json with values from a dicom header,
    optionally can update with values from a spreadsheet or via values passed in as additional arguments with the -k
    --additional_arguments flag. This command be accessed after installation of pypet2bids via
    `updatepetjsonfromdicom`.
    """
    dicom_update_parser = argparse.ArgumentParser(
        description="Updates a PET json with values from a dicom header "
        "optionally can update with values from a spreadsheet or "
        "via values passed in as additional arguments"
    )
    dicom_update_parser.add_argument(
        "-j", "--json", help="path to json to update", required=True
    )
    dicom_update_parser.add_argument(
        "-d", "--dicom", help="path to dicom to extract values from", required=True
    )
    dicom_update_parser.add_argument(
        "-m", "--metadata-path", help="path to metadata json", default=None
    )
    dicom_update_parser.add_argument(
        "-k",
        "--additional_arguments",
        help="additional key value pairs to update json with",
        nargs="*",
        action=helper_functions.ParseKwargs,
        default={},
    )

    args = dicom_update_parser.parse_args()

    try:
        # get missing values
        missing_values = check_json(args.json, silent=True)
    except FileNotFoundError:
        with open(args.json, "w") as outfile:
            json.dump({}, outfile)
        missing_values = check_json(args.json, silent=True)

    # load dicom header
    dicom_header = pydicom.dcmread(args.dicom, stop_before_pixels=True)

    if args.metadata_path:
        spreadsheet_metadata = get_metadata_from_spreadsheet(
            args.metadata_path, args.dicom, dicom_header, **args.additional_arguments
        )
        # update json
        update_json_with_dicom_value(
            args.json,
            missing_values,
            dicom_header,
            silent=True,
            spreadsheet_metadata=spreadsheet_metadata["nifti_json"],
            **args.additional_arguments,
        )

        JsonMAJ(args.json, update_values=spreadsheet_metadata["nifti_json"]).update()
    else:
        update_json_with_dicom_value(
            args.json,
            missing_values,
            dicom_header,
            silent=True,
            **args.additional_arguments,
        )

    JsonMAJ(args.json, update_values=args.additional_arguments).update()

    # Normalize after all DICOM, spreadsheet and command-line overrides.
    j = JsonMAJ(args.json)
    radio_inputs = check_meta_radio_inputs(j.json_data)
    j.remove("MolecularWeight", "MolecularWeightUnits")
    if radio_inputs:
        j.update(radio_inputs)

    # check json again after updating
    check_json(
        args.json,
        required=True,
        recommended=True,
        silent=False,
        logger_name="check_json",
    )


def update_json_cli():
    """
    Updates a json file with user supplied values or values from a spreadsheet. This command can be accessed after
    conversion via `updatepetjson` if so required.
    """
    update_json_parser = argparse.ArgumentParser(
        description="Updates a json file with user supplied values or values "
        "from a spreadsheet. This command can be accessed after "
        "conversion via `updatepetjson` if so required. Primarily"
        "intended to 'touch up' or create sidecar json files."
    )
    update_json_parser.add_argument(
        "-j", "--json", help="path to json to update", required=True
    )
    update_json_parser.add_argument(
        "-k",
        "--additional_arguments",
        help="additional key value pairs to update json with",
        nargs="*",
        action=helper_functions.ParseKwargs,
        default={},
    )
    update_json_parser.add_argument(
        "-m", "--metadata-path", help="path to metadata json", default=None
    )

    update_json_args = update_json_parser.parse_args()

    if update_json_args.metadata_path:
        nifti_sidecar_metadata = (
            get_metadata_from_spreadsheet(
                update_json_args.metadata_path, update_json_args.json
            )
        )["nifti_json"]
    else:
        nifti_sidecar_metadata = {}

    j = JsonMAJ(update_json_args.json, update_values=nifti_sidecar_metadata)
    j.update()
    j.update(update_json_args.additional_arguments)

    # check meta radio inputs and migrate legacy molecular-weight field names
    radio_inputs = check_meta_radio_inputs(j.json_data)
    j.remove("MolecularWeight", "MolecularWeightUnits")
    if radio_inputs:
        j.update(radio_inputs)

    # check json again after updating
    check_json(
        update_json_args.json,
        required=True,
        recommended=True,
        silent=False,
        logger_name="check_json",
    )


def get_radionuclide(pydicom_dicom):
    """
    Gets the radionuclide if given a pydicom_object if
    pydicom_object.RadiopharmaceuticalInformationSequence[0].RadionuclideCodeSequence exists

    :param pydicom_dicom: dicom object collected by pydicom.dcmread("dicom_file.img")
    :return: Labeled Radionuclide e.g. 11Carbon, 18Flourine
    """
    radionuclide = ""
    try:
        radiopharmaceutical_information_sequence = (
            pydicom_dicom.RadiopharmaceuticalInformationSequence
        )
        radionuclide_code_sequence = radiopharmaceutical_information_sequence[
            0
        ].RadionuclideCodeSequence
        code_value = radionuclide_code_sequence[0].CodeValue
        code_meaning = radionuclide_code_sequence[0].CodeMeaning
        extraction_good = True
    except AttributeError:
        logger.info(
            "Unable to extract RadioNuclideCodeSequence from RadiopharmaceuticalInformationSequence"
        )
        extraction_good = False

    if extraction_good:
        # check to see if these nucleotides appear in our verified values
        verified_nucleotides = metadata_dictionaries["dicom2bids"]["RadionuclideCodes"]

        check_code_value = ""
        check_code_meaning = ""

        if code_value in verified_nucleotides.keys():
            check_code_value = code_value
        else:
            logger.warning(
                f"Radionuclide Code {code_value} does not match any known codes in dcm2bids.json\n"
                f"will attempt to infer from code meaning {code_meaning}"
            )

        if code_meaning in verified_nucleotides.values():
            radionuclide = re.sub(r"\^", "", code_meaning)
            check_code_meaning = code_meaning
        else:
            logger.warning(
                f"Radionuclide Meaning {code_meaning} not in known values in dcm2bids json"
            )
            if code_value in verified_nucleotides.keys():
                radionuclide = re.sub(r"\^", "", verified_nucleotides[code_value])

        # final check
        if check_code_meaning and check_code_value:
            pass
        else:
            logger.warning(
                f"WARNING!!!! Possible mismatch between nuclide code meaning {code_meaning} and {code_value} in dicom "
                f"header"
            )

    return radionuclide


def _radio_unit_factor(unit, quantity):
    """Conversion to canonical SI-scaled units; NaN if incompatible."""
    if not isinstance(unit, str):
        return math.nan
    unit = unit.strip().replace("µ", "u").replace("μ", "u")
    activity = {
        "Bq": 1,
        "kBq": 1e3,
        "MBq": 1e6,
        "GBq": 1e9,
        "TBq": 1e12,
        "Ci": 3.7e10,
        "mCi": 3.7e7,
        "uCi": 3.7e4,
    }
    mass = {"kg": 1e3, "g": 1, "mg": 1e-3, "ug": 1e-6, "ng": 1e-9}
    amount = {"mol": 1, "mmol": 1e-3, "umol": 1e-6, "nmol": 1e-9, "pmol": 1e-12}
    numerator, denominator = {
        "InjectedRadioactivity": (activity, None),
        "InjectedMass": ({**mass, **amount}, None),
        "SpecificRadioactivity": (activity, mass),
        "MolarActivity": (activity, amount),
        "MolecularWeight": (mass, amount),
    }[quantity]
    parts = [part.strip() for part in unit.split("/")]
    if denominator is None and len(parts) == 1:
        return numerator.get(parts[0], math.nan)
    if denominator is not None and len(parts) == 2:
        return numerator.get(parts[0], math.nan) / denominator.get(parts[1], math.nan)
    return math.nan


def _injected_mass_dimension(unit):
    """Return whether InjectedMass is expressed as physical mass or amount."""
    if not isinstance(unit, str):
        return None
    unit = unit.strip().replace("µ", "u").replace("μ", "u")
    if unit in {"kg", "g", "mg", "ug", "ng"}:
        return "mass"
    if unit in {"mol", "mmol", "umol", "nmol", "pmol"}:
        return "amount"
    return None


def check_meta_radio_inputs(kwargs: dict, logger="pypet2bids") -> dict:
    """Check radiotracer quantities and infer missing values with explicit units.

    Defaults: InjectedRadioactivity in MBq, InjectedMass in ug,
    SpecificRadioactivity in Bq/g, MolarActivity in GBq/umol and
    TracerMolecularWeight in g/mol. Legacy MolecularWeight fields are accepted
    as input aliases. Supply each corresponding <Name>Units field to override
    its default. Specific radioactivity may use any supported ratio commensurate
    with Bq/g; for example, 1 MBq/ug equals 1e12 Bq/g, not 1 Bq/g.

    Supported activity units: Bq, kBq, MBq, GBq, TBq, Ci, mCi, uCi; mass units:
    kg, g, mg, ug, ng; amount units: mol, mmol, umol, nmol, pmol. InjectedMass
    accepts either mass or amount units; its dimension selects specific or molar
    activity relations. Micro signs are accepted as 'u'. Unsupported/incompatible
    units are warned about and excluded from calculations, rather than relabelled.

    Supplied values and units are preserved. Inferred values use requested units
    or the defaults. Only supplied input pairs are used; inferred quantities
    are not fed back into calculations. Non-numeric inputs and zero denominators
    yield 'n/a' for absent output quantities without overwriting measurements.
    Consistency uses relative tolerance 1e-5 and absolute tolerance 1e-12 in the
    target's declared units. Returns a metadata update; does not mutate kwargs.

    .. seealso::
       :doc:`Radiotracer quantity inference </radioactivity>` for the formulas,
       unit conversions, and worked examples.
    """
    logger = helper_functions.logger(logger)
    defaults = {
        "InjectedRadioactivity": "MBq",
        "InjectedMass": "ug",
        "SpecificRadioactivity": "Bq/g",
        "MolarActivity": "GBq/umol",
        "MolecularWeight": "g/mol",
    }
    field_names = {
        "InjectedRadioactivity": ("InjectedRadioactivity",),
        "InjectedMass": ("InjectedMass",),
        "SpecificRadioactivity": ("SpecificRadioactivity",),
        "MolarActivity": ("MolarActivity",),
        "MolecularWeight": ("TracerMolecularWeight", "MolecularWeight"),
    }
    output_names = {name: aliases[0] for name, aliases in field_names.items()}
    data_out, values, factors, units = {}, {}, {}, {}
    present = set()

    def supplied(value):
        return value is not None and not (isinstance(value, str) and value == "")

    def alias_supplied(value):
        if value is None:
            return False
        if isinstance(value, str):
            return value.strip().lower() not in {"", "none"}
        try:
            return len(value) > 0
        except TypeError:
            return True

    for name, default in defaults.items():
        aliases = field_names[name]
        if name == "MolecularWeight":
            standard_value = kwargs.get(aliases[0])
            legacy_value = kwargs.get(aliases[1])
            standard_unit = kwargs.get(aliases[0] + "Units")
            legacy_unit = kwargs.get(aliases[1] + "Units")
            standard_present = alias_supplied(standard_value)
            legacy_present = alias_supplied(legacy_value)
            standard_unit_present = alias_supplied(standard_unit)
            legacy_unit_present = alias_supplied(legacy_unit)

            if standard_present:
                value = standard_value
                unit = standard_unit if standard_unit_present else default
                if legacy_present:
                    logger.warning(
                        "Both TracerMolecularWeight and legacy MolecularWeight "
                        "were supplied; using TracerMolecularWeight."
                    )
                if legacy_unit_present:
                    logger.warning(
                        "Legacy MolecularWeightUnits was supplied with "
                        "TracerMolecularWeight; using "
                        "TracerMolecularWeightUnits or its default."
                    )
            elif legacy_present:
                value = legacy_value
                unit = legacy_unit if legacy_unit_present else default
            else:
                value = None
                unit = (
                    standard_unit
                    if standard_unit_present
                    else legacy_unit
                    if legacy_unit_present
                    else default
                )
            unit_was_supplied = standard_unit_present or legacy_unit_present
        else:
            value = kwargs.get(name)
            unit = kwargs.get(name + "Units")
            unit_was_supplied = supplied(unit)
            if not unit_was_supplied:
                unit = default

        # Zero is a supplied value; None and empty strings are missing.
        has_value = supplied(value)
        units[name] = unit
        factors[name] = _radio_unit_factor(unit, name)
        if math.isnan(factors[name]) and (has_value or unit_was_supplied):
            logger.warning(
                "Unsupported or incompatible %sUnits: %r", output_names[name], unit
            )
        if has_value:
            present.add(name)
            data_out[output_names[name]] = value
            data_out[output_names[name] + "Units"] = unit
            numeric = _radio_numeric(value)
            if numeric >= 0 and not (name == "MolecularWeight" and numeric == 0):
                values[name] = numeric * factors[name]
        elif name == "MolecularWeight" and unit_was_supplied:
            data_out[output_names[name] + "Units"] = unit

    # Work internally in Bq; InjectedMass in g or mol; Bq/g; Bq/mol; and g/mol.
    relations = []
    injected_mass_dimension = _injected_mass_dimension(units["InjectedMass"])
    if injected_mass_dimension == "mass":
        relations.extend(
            [
                (
                    "SpecificRadioactivity",
                    "InjectedRadioactivity",
                    "InjectedMass",
                    True,
                ),
                (
                    "InjectedMass",
                    "InjectedRadioactivity",
                    "SpecificRadioactivity",
                    True,
                ),
                (
                    "InjectedRadioactivity",
                    "InjectedMass",
                    "SpecificRadioactivity",
                    False,
                ),
            ]
        )
    elif injected_mass_dimension == "amount":
        relations.extend(
            [
                ("MolarActivity", "InjectedRadioactivity", "InjectedMass", True),
                ("InjectedMass", "InjectedRadioactivity", "MolarActivity", True),
                ("InjectedRadioactivity", "InjectedMass", "MolarActivity", False),
            ]
        )
    relations.extend(
        [
            ("SpecificRadioactivity", "MolarActivity", "MolecularWeight", True),
            ("MolecularWeight", "MolarActivity", "SpecificRadioactivity", True),
            ("MolarActivity", "MolecularWeight", "SpecificRadioactivity", False),
        ]
    )
    for target, first, second, divide in relations:
        if first not in present or second not in present:
            continue
        a, b = values.get(first, math.nan), values.get(second, math.nan)
        inferred = math.nan
        if math.isfinite(a) and math.isfinite(b):
            if divide:
                if b != 0:
                    inferred = a / b
                else:
                    logger.warning(
                        "Cannot infer %s from zero %s.",
                        output_names[target],
                        output_names[second],
                    )
            else:
                inferred = a * b
        inferred /= factors[target]
        if math.isfinite(inferred):
            output_name = output_names[target]
            supplied = _radio_numeric(data_out.get(output_name))
            if math.isfinite(supplied) and not math.isclose(
                supplied, inferred, rel_tol=1e-5, abs_tol=1e-12
            ):
                logger.warning(
                    "Inferred %s does not match %s and %s; check values and units.",
                    output_names[target],
                    output_names[first],
                    output_names[second],
                )
            if target not in present and (
                output_name not in data_out or data_out[output_name] == "n/a"
            ):
                data_out[output_name] = inferred
                data_out[output_name + "Units"] = units[target]
        elif target not in present and output_names[target] not in data_out:
            data_out[output_names[target]] = "n/a"
            data_out[output_names[target] + "Units"] = "n/a"
    return data_out


def _radio_numeric(value):
    """Accept finite real scalars and numeric text, but not booleans or arrays."""
    if isinstance(value, bool) or not isinstance(value, (Real, str)):
        return math.nan
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return math.nan
    return number if math.isfinite(number) else math.nan


def get_metadata_from_spreadsheet(
    metadata_path: Union[str, Path],
    image_folder,
    image_header_dict={},
    warn_missing=True,
    **additional_arguments,
) -> dict:
    """
    Extracts metadata from a spreadsheet and returns a dictionary of metadata organized under
    three main keys: nifti_json, blood_json, and blood_tsv

    :param metadata_path: path to a spreadsheet
    :type metadata_path: [str, pathlib.Path]
    :param image_folder: path to image folder
    :type image_folder: [str, pathlib.Path]
    :param image_header_dict: dictionary of image header values
    :type image_header_dict: dict
    :param warn_missing: warn about mandatory fields absent from the spreadsheet
    :type warn_missing: bool
    :param additional_arguments: additional arguments to pass on, typically user sourced key value pairs
    :type additional_arguments: dict
    :return: dictionary of metadata
    :rtype: dict
    """
    # Import is_pet here to avoid circular import
    try:
        import is_pet
    except ModuleNotFoundError:
        import pypet2bids.is_pet as is_pet

    spreadsheet_metadata = {"nifti_json": {}, "blood_json": {}, "blood_tsv": {}}
    spreadsheet_values = {}
    if Path(metadata_path).is_file():
        spreadsheet_values = helper_functions.single_spreadsheet_reader(
            path_to_spreadsheet=metadata_path,
            dicom_metadata=image_header_dict,
            warn_missing=warn_missing,
            **additional_arguments,
        )

    if Path(metadata_path).is_dir() or metadata_path == "":
        # we accept folder input as well as no input, in the
        # event of no input we search for spreadsheets in the
        # image folder
        spreadsheets = []
        if metadata_path == "":
            metadata_path = image_folder
            # check parent folder of image folder as spreadsheets are sometimes placed near
            spreadsheets += helper_functions.collect_spreadsheets(
                Path(image_folder).parent
            )

        spreadsheets += helper_functions.collect_spreadsheets(metadata_path)
        pet_spreadsheets = [
            spreadsheet for spreadsheet in spreadsheets if is_pet.pet_file(spreadsheet)
        ]
        spread_sheet_values = {}

        for pet_spreadsheet in pet_spreadsheets:
            spreadsheet_values.update(
                helper_functions.single_spreadsheet_reader(
                    path_to_spreadsheet=pet_spreadsheet,
                    dicom_metadata=image_header_dict,
                    warn_missing=warn_missing,
                    **additional_arguments,
                )
            )

        # remove any dates from the spreadsheet time values
    for key, value in spreadsheet_values.items():
        field_schema = metadata_dictionaries["schema"]["objects"]["metadata"].get(
            key, {}
        )
        if (
            field_schema.get("type") == "string"
            and field_schema.get("format") == "time"
        ):
            parsed_time = None
            if isinstance(value, str):
                # check to see if the value converts to a datetime object with a date
                try:
                    stripped_value = value.strip()
                    if re.fullmatch(r"\d{6}", stripped_value):
                        parsed_time = datetime.datetime.strptime(
                            stripped_value, "%H%M%S"
                        ).time()
                    else:
                        parsed_time = parser.parse(value).time()
                except ValueError:
                    pass
            elif isinstance(value, datetime.datetime):
                parsed_time = value.time()
            elif isinstance(value, Timestamp):
                parsed_time = value.to_pydatetime().time()
            elif isinstance(value, datetime.time):
                parsed_time = value
            elif (
                isinstance(value, Real)
                and not isinstance(value, bool)
                and float(value).is_integer()
            ):
                try:
                    compact_time = str(int(value)).zfill(6)
                    if len(compact_time) == 6:
                        parsed_time = datetime.datetime.strptime(
                            compact_time, "%H%M%S"
                        ).time()
                except ValueError:
                    pass

            if parsed_time is not None:
                spreadsheet_values[key] = parsed_time.strftime("%H:%M:%S")

    # check for any blood (tsv) data or otherwise in the given spreadsheet values
    blood_tsv_columns = [
        "time",
        "plasma_radioactivity",
        "metabolite_parent_fraction",
        "whole_blood_radioactivity",
    ]
    blood_json_columns = [
        "PlasmaAvail",
        "WholeBloodAvail",
        "MetaboliteAvail",
        "MetaboliteMethod",
        "MetaboliteRecoveryCorrectionApplied",
        "DispersionCorrected",
    ]

    # check for existing tsv columns
    for column in blood_tsv_columns:
        try:
            values = spreadsheet_values[column]
            spreadsheet_metadata["blood_tsv"][column] = values
            # pop found data from spreadsheet values after it's been found
            spreadsheet_values.pop(column)
        except KeyError:
            pass

    # even out the values in the blood tsv columns if they're different lengths by appending zeros to the end
    # of each column/list
    # determine the longest column
    column_lengths = [
        len(column) for column in spreadsheet_metadata["blood_tsv"].values()
    ]

    try:
        longest_column = max(column_lengths)
    except ValueError:
        # columns are all the same length or there are no columns
        longest_column = None
    if longest_column:
        # iterate over each column, determine how many zeros to append to the end of each column
        for column in spreadsheet_metadata["blood_tsv"].keys():
            zeros_to_append = longest_column - len(
                spreadsheet_metadata["blood_tsv"][column]
            )
            spreadsheet_metadata["blood_tsv"][column] += [0] * zeros_to_append
    
    

    # check for existing blood json values
    for column in blood_json_columns:
        try:
            values = spreadsheet_values[column]
            spreadsheet_metadata["blood_json"][column] = values
            # pop found data from spreadsheet values after it's been found
            spreadsheet_values.pop(column)
        except KeyError:
            pass

    if not spreadsheet_metadata.get("nifti_json", None):
        spreadsheet_metadata["nifti_json"] = {}
    spreadsheet_metadata["nifti_json"].update(spreadsheet_values)

    return spreadsheet_metadata


if __name__ == "__main__":
    update_json_cli()
