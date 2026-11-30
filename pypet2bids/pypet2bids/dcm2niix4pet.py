"""
This module acts as a simple wrapper around dcm2niix, it takes all of the same arguments as dcm2niix but does a little
bit of extra work to conform the output nifti and json from dcm2niix to the PET BIDS specification. Additionally, but
optionally, this module can collect blood or physiological data/metadata from spreadsheet files if the path of that
spreadsheet file as well as a python module/script written to interpret it are provided in addition to relevant dcm2niix
commands.

For more details see the CLI portion of this module or the documentation for the main class Dcm2niix4PET


| *Authors: Anthony Galassi*
| *Copyright OpenNeuroPET team*
"""

import pathlib
import sys
import textwrap
from json_maj.main import JsonMAJ
from platform import system
import subprocess
import pandas as pd
import nibabel
from os.path import join
from os import chmod
from os import listdir, walk, environ
from pathlib import Path
import json
import pydicom
import re
from tempfile import TemporaryDirectory
import shutil
import argparse
import importlib
import zipfile
import stat
import tarfile
import logging


try:
    import helper_functions
    import is_pet
    from update_json_pet_file import (
        check_json,
        update_json_with_dicom_value,
        update_json_with_dicom_value_cli,
        get_radionuclide,
        check_meta_radio_inputs,
        metadata_dictionaries,
        get_metadata_from_spreadsheet,
    )
    from telemetry import (
        send_telemetry,
        count_input_files,
        telemetry_enabled,
        count_output_files,
    )
    from read_dicom import (
        read_dicom_header,
        read_dicom_frames,
        read_sampled_dicom_frames,
        reduce_dicom_frames,
    )
    from sort_dcm import sort_dicom_files
    import timing
except ModuleNotFoundError:
    import pypet2bids.helper_functions as helper_functions
    import pypet2bids.is_pet as is_pet
    import pypet2bids.timing as timing
    from pypet2bids.update_json_pet_file import (
        check_json,
        update_json_with_dicom_value,
        update_json_with_dicom_value_cli,
        get_radionuclide,
        check_meta_radio_inputs,
        metadata_dictionaries,
        get_metadata_from_spreadsheet,
    )
    from pypet2bids.telemetry import (
        send_telemetry,
        count_input_files,
        telemetry_enabled,
        count_output_files,
    )
    from pypet2bids.read_dicom import (
        read_dicom_header,
        read_dicom_frames,
        read_sampled_dicom_frames,
        reduce_dicom_frames,
    )
    from pypet2bids.sort_dcm import sort_dicom_files

logger = helper_functions.logger("pypet2bids")

module_folder = Path(__file__).parent.resolve()
python_folder = module_folder.parent
pet2bids_folder = python_folder.parent
metadata_folder = join(pet2bids_folder, "metadata")

# check to see if config file exists
home_dir = Path.home()
pypet2bids_config = home_dir / ".pet2bidsconfig"
if pypet2bids_config.exists():
    # check to see if the template json var is set and valid
    default_metadata_json = helper_functions.check_pet2bids_config(
        "DEFAULT_METADATA_JSON"
    )
    if default_metadata_json and Path(str(default_metadata_json)).exists():
        # do nothing
        pass
    elif default_metadata_json and not Path(str(default_metadata_json)).exists():
        # Copy template to the specified path
        try:
            # Ensure the parent directory exists before copying
            Path(default_metadata_json).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(
                Path(metadata_folder) / "template_json.json", default_metadata_json
            )
        except FileNotFoundError:
            # Fallback to module folder template
            Path(default_metadata_json).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(module_folder / "template_json.json", default_metadata_json)
    else:
        # No DEFAULT_METADATA_JSON set in config, do nothing
        pass
else:
    # if it doesn't exist use the default one included in this library
    helper_functions.modify_config_file(
        "DEFAULT_METADATA_JSON", module_folder / "template_json.json"
    )
    # set the default metadata json to the template json included in this library in our environment so
    # we don't trip up retrieval of the default metadata json later
    environ["DEFAULT_METADATA_JSON"] = str(module_folder / "template_json.json")
    default_metadata_json = module_folder / "template_json.json"


def dicom_datetime_to_dcm2niix_time(dicom=None, date="", time=""):
    """
    Dcm2niix provides the option of outputting the scan data and time into the .nii and .json filename at the time of
    conversion if '%t' is provided following the '-f' flag. The result is the addition of a date time string of the
    format. This function similarly generates the same datetime string from a dicom header.

    :param dicom: pydicom.dataset.FileDataset object or a path to a dicom
    :param date: a given date, used in conjunction with time to supply a date time
    :param time: a given time, used in conjunction with date

    :return: a datetime string that corresponds to the converted filenames from dcm2niix when used with the `-f %t` flag
    """
    parsed_time = ""
    parsed_date = ""
    if dicom:
        if type(dicom) is pydicom.dataset.FileDataset:
            # do nothing
            pass
        elif type(dicom) is str:
            try:
                dicom_path = Path(dicom)
                dicom = pydicom.dcmread(dicom_path)
            except TypeError:
                raise TypeError(
                    f"dicom {dicom} must be either a pydicom.dataset.FileDataSet object or a "
                    f"valid path to a dicom file"
                )

        parsed_date = dicom.StudyDate
        parsed_time = str(round(float(dicom.StudyTime)))

    elif date and time:
        parsed_date = date
        parsed_time = str(round(float(time)))

    if len(parsed_time) < 6:
        zeros_to_pad = 6 - len(parsed_time)
        parsed_time = zeros_to_pad * "0" + parsed_time

    return parsed_date + parsed_time


def collect_date_time_from_file_name(file_name):
    """
    Collects the date and time from a nifti or a json produced by dcm2niix when dcm2niix is run with the options
    %p_%i_%t_%s. This datetime us used to match a dicom header object to the resultant file. E.G. if there are missing
    BIDS fields in the json produced by dcm2niix it's hopeful that the dicom header may contain the missing info.
    :param file_name: name of the file to extract the date time info from, this should be a json output file from
    dcm2niix
    :return: a date and time object
    """
    date_time_string = re.search(r"(?!\_)[0-9]{14}(?=\_)", file_name)
    if date_time_string:
        date = date_time_string[0][0:8]
        time = date_time_string[0][8:]
    else:
        raise Exception(f"Unable to parse date_time string from filename: {file_name}")

    return date, time


def use_included_binary():
    # get system platform
    systems_system = system().lower()
    module_folder = Path(__file__).parent.resolve()
    binary_folder = module_folder / "dcm2niix_binaries"
    dcm2niix_zip = "dcm2niix_{}.zip"
    if "darwin" in systems_system:
        zipped = binary_folder / dcm2niix_zip.format("mac")
    elif "linux" in systems_system:
        zipped = binary_folder / dcm2niix_zip.format("lnx")
    elif "windows" in systems_system:
        zipped = binary_folder / dcm2niix_zip.format("win")
    else:
        raise ValueError(
            f"System must be Darwin, Linux, or Windows to use included binaries, got {system()}"
        )

    # Check if binary already exists
    if systems_system == "windows":
        dcm2niix_binary = binary_folder / "dcm2niix.exe"
    else:
        dcm2niix_binary = binary_folder / "dcm2niix"

    # Only extract if binary doesn't exist
    if not dcm2niix_binary.exists() and zipped.exists():
        try:
            with zipfile.ZipFile(zipped, "r") as ref:
                ref.extractall(zipped.parent)
        except zipfile.BadZipFile as e:
            logger.error(
                f"Unable to extract {zipped}, try manually setting DCM2NIIX_PATH in env or .pypet2bids_config"
            )
            raise e

    # Check to make sure binary is there and set permissions
    if dcm2niix_binary.exists():
        if systems_system != "windows":
            chmod(dcm2niix_binary, stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        helper_functions.modify_config_file("DCM2NIIX_PATH", dcm2niix_binary)
        return dcm2niix_binary
    else:
        return None



def check_frame_timing(json_path):
    """Repair or flag broken frame start times in a PET sidecar.

    Some scanners (e.g. GE Discovery LS dynamics) stamp every frame with the
    same AcquisitionTime, so dcm2niix writes FrameTimesStart = [0, 0, ...].
    FrameReferenceTime still varies per frame. For GE it is the frame start
    (171/171 series in an NCI Imaging Data Commons survey), so it is used
    directly. For other vendors the suggested starts are logged rather than
    written, because their conventions (midpoint, Tave) are less certain.
    """
    sidecar = JsonMAJ(json_path=str(json_path), bids_null=True)
    fts = sidecar.get("FrameTimesStart")
    frt = sidecar.get("FrameReferenceTime")
    dur = sidecar.get("FrameDuration")
    manufacturer = sidecar.get("Manufacturer")
    if (
        isinstance(fts, list)
        and isinstance(frt, list)
        and isinstance(dur, list)
        and len(fts) == len(frt) == len(dur) > 1
        and len(set(fts)) < len(fts)
        and len(set(frt)) == len(frt)
    ):
        starts = timing.frame_starts_from_reference_times(
            frt, dur, manufacturer, sidecar.get("RadionuclideHalfLife")
        )
        if starts is not None and str(manufacturer).upper().startswith("GE"):
            sidecar.update({"FrameTimesStart": starts})
            logger.warning(
                "FrameTimesStart repeated values across frames (frames share one "
                "AcquisitionTime); replaced with FrameReferenceTime, which GE "
                "writes as the frame start."
            )
        else:
            # ERROR level so it is shown by default (non-verbose runs show errors only)
            logger.error(
                "FrameTimesStart repeats values across frames, so frame start times "
                "are unreliable. FrameReferenceTime-based estimate under the "
                f"{manufacturer} convention: {starts}. Supply FrameTimesStart "
                "with --kwargs if known."
            )
    for problem in timing.frame_timing_problems(
        json.loads(Path(json_path).read_text())
    ):
        logger.error(f"Frame timing check: {problem} ({json_path})")


class Dcm2niix4PET:
    def __init__(
        self,
        image_folder,
        destination_path=None,
        metadata_path=None,
        additional_arguments={},
        dcm2niix_options="",
        file_format="%p_%i_%t_%s",
        silent=False,
        verbose=False,
        tempdir_location=None,
        ezbids=False,
        ignore_dcm2niix_errors=False,
        make_no_mistakes=False,
    ):
        """
        This class is a simple wrapper for dcm2niix and contains methods to do the following in order:
            - Convert a set of dicoms into .nii and .json sidecar files
            - Inspect the .json sidecar files for any missing BIDS PET fields or values
            - If there are missing BIDS PET fields or values this class will attempt to extract them from the dicom
            header, a simlpy formatted metadata file, and lastly from user supplied key pair
            arguments.

        # class is instantiated:
        converter = Dcm2niix4PET(...)
        # then conversion is run by calling run_dcm2niix
        converter.run_dcm2niix()

        Conversion is performed in a temporary directory to make matching dicom headers to dcm2niix output files easier
        (and to avoid leaving intermediary files persisting on disc). After which, these files are then moved the
        destination directory.

        :param image_folder: folder containing a single series/session of dicoms
        :param destination_path: destination path for dcm2niix output nii and json files
        :param metadata_path: path to excel, csv, or text file with PET metadata (radioligand, blood, etc etc)
        :param file_format: the file format that we want dcm2niix to use, by default %p_%i_%t_%s
        %p -> protocol
        %i -> ID of patient
        %t -> time
        %s -> series number
        :param additional_arguments: user supplied key value pairs, E.g. TimeZero=\"12:12:12\", InjectedRadioactivity=1
        this key value pair will overwrite any fields in the dcm2niix produced nifti sidecar.json as it is assumed that
        the user knows more about converting their data than the heuristics within dcm2niix, this library, or even the
        dicom header
        :param tempdir_location: user supplied base location for temporary directory (override system default)
        :param silent: hide all log output
        :param verbose: display informational, warning, and debug messages
        :param tempdir_location: location to create the temporary directory, for use on constrained systems
        :param make_no_mistakes: read every DICOM header when recovering per-frame correction factors
        """

        self.silent = silent
        self.verbose = verbose
        logger.disabled = silent
        logger.setLevel(logging.DEBUG if verbose else logging.ERROR)
        self.frame_headers = None
        self.make_no_mistakes = make_no_mistakes

        # check to see if dcm2niix is installed
        self.blood_json = None
        self.blood_tsv = None
        self.telemetry_data = {}
        self.ezbids = ezbids
        self.dcm2niix_path = self.check_for_dcm2niix()
        self.metadata_path = metadata_path
        if not self.dcm2niix_path:
            logger.error(
                "dcm2niix not found, this module depends on it for conversions, exiting."
            )
            sys.exit(1)
        self.ignore_dcm2niix_errors = ignore_dcm2niix_errors
        # check for the version of dcm2niix
        minimum_version = "v1.0.20220720"
        version_string = subprocess.run([self.dcm2niix_path, "-v"], capture_output=True)
        version = re.search(r"v[0-9].[0-9].{8}[0-9]", str(version_string.stdout))

        if version:
            # compare with minimum version
            if version[0] < minimum_version:
                logger.warning(
                    f"Minimum version {minimum_version} of dcm2niix is recommended, found "
                    f"installed version {version[0]} at {self.dcm2niix_path}."
                )

        # set user supplied tempdir if it exists, else None.
        self.tempdir_location = tempdir_location
        self.image_folder = Path(image_folder)
        # if the input is a tar file we will expand the tar in a temporary dir
        self._tmp_image_folder = None
        if self.image_folder.is_file() and "tar" in self.image_folder.name.lower():
            try:
                # also check to see if there are any metadata files located with the tar
                metadata_files = helper_functions.collect_spreadsheets(
                    self.image_folder.parent
                )
                self._tmp_image_folder = TemporaryDirectory()
                with tarfile.open(self.image_folder, "r:*") as tar:
                    tar.extractall(self._tmp_image_folder.name)
                    self.image_folder = Path(self._tmp_image_folder.name)
                    # copy those metadata files over to the same directory as the dicoms
                    for mf in metadata_files:
                        shutil.copy2(mf, self.image_folder)
            except (tarfile.TarError, OSError, UnicodeDecodeError) as e:
                logger.error(
                    f"Failed to extract {self.image_folder}: {e}", exc_info=True
                )
                self.cleanup()
                raise RuntimeError(
                    f"Archive extraction failed for {self.image_folder}"
                ) from e

        self.destination_folder = None

        # if we're provided an entire file path just use that no matter what, we're assuming the user knows what they
        # are doing in that case
        self.full_file_path_given = False

        for part in Path(destination_path).parts:
            if ".nii" in part or ".nii.gz" in part:
                self.full_file_path_given = True
                self.destination_folder = Path(destination_path).parent
                # replace .nii and .nii.gz
                self.destination_path = Path(
                    str(destination_path).replace(".nii", "").replace(".gz", "")
                )
                break

        # replace the suffix in the destination path with '' if a non-nifti full file path is give
        if Path(destination_path).suffix:
            self.full_file_path_given = True
            self.destination_folder = Path(destination_path).parent
            self.destination_path = Path(destination_path).with_suffix("")

        if not self.full_file_path_given:
            if not destination_path:
                self.destination_path = self.image_folder
                self.destination_folder = self.image_folder
            else:
                self.destination_folder = Path(destination_path)
                self.destination_path = self.destination_folder

        # extract PET filename parts from destination path if given
        self.subject_id = helper_functions.collect_bids_part(
            "sub", str(self.destination_path)
        )
        self.session_id = helper_functions.collect_bids_part(
            "ses", str(self.destination_path)
        )
        self.task = helper_functions.collect_bids_part(
            "task", str(self.destination_path)
        )
        self.tracer = helper_functions.collect_bids_part(
            "trc", str(self.destination_path)
        )
        self.reconstruction_method = helper_functions.collect_bids_part(
            "rec", str(self.destination_path)
        )
        self.run_id = helper_functions.collect_bids_part(
            "run", str(self.destination_path)
        )

        self.file_name_slug = None

        # we keep track of PET metadata in this spreadsheet metadata_dict, that includes nifti, _blood.json, and
        # _blood.tsv data
        self.spreadsheet_metadata = {
            "nifti_json": {},
            "blood_json": {},
            "blood_tsv": {},
        }
        self.dicom_headers = self.extract_dicom_headers()
        # we consider values stored in a default JSON file to be additional arguments, we load those
        # values first and then overwrite them with any user supplied values

        # check to make sure the dicom is a PET dicom
        modalities = [dicom.Modality for dicom in self.dicom_headers.values()]
        non_pet_dicom = [modality for modality in modalities if modality != "PT"]

        if len(non_pet_dicom) > 0:
            logger.warning(
                f"Non PET dicoms found in {self.image_folder}. Modalities f{non_pet_dicom} detected"
            )

        # load config file
        default_json_path = helper_functions.check_pet2bids_config(
            "DEFAULT_METADATA_JSON"
        )
        if default_json_path and Path(default_json_path).exists():
            with open(default_json_path, "r") as json_file:
                try:
                    self.spreadsheet_metadata.update(json.load(json_file))
                except json.decoder.JSONDecodeError:
                    logger.warning(
                        f"Unable to load default metadata json file at {default_json_path}, skipping."
                    )

        self.additional_arguments = additional_arguments

        if metadata_path or metadata_path == "":
            self.metadata_path = Path(metadata_path)
            if not self.spreadsheet_metadata.get("nifti_json", None):
                self.spreadsheet_metadata["nifti_json"] = {}

            load_spreadsheet_data = get_metadata_from_spreadsheet(
                metadata_path=self.metadata_path,
                image_folder=self.image_folder,
                image_header_dict=self.dicom_headers[next(iter(self.dicom_headers))],
                warn_missing=False,
                **self.additional_arguments,
            )

            self.spreadsheet_metadata["nifti_json"].update(
                load_spreadsheet_data["nifti_json"]
            )
            self.spreadsheet_metadata["blood_tsv"].update(
                load_spreadsheet_data["blood_tsv"]
            )
            self.spreadsheet_metadata["blood_json"].update(
                load_spreadsheet_data["blood_json"]
            )

            # we default to these options, a user may supply their own combination, this will allow full customization of all
        # but the file arguments for dcm2niix
        if dcm2niix_options:
            # Filter out -f flag and its value from custom options since file format is handled separately
            options_list = dcm2niix_options.split()
            filtered_options = []
            i = 0
            while i < len(options_list):
                if options_list[i] == "-f" and i + 1 < len(options_list):
                    # Skip -f and its value
                    i += 2
                else:
                    filtered_options.append(options_list[i])
                    i += 1
            self.dcm2niix_options = " ".join(filtered_options)
        else:
            # Check for dcm2niix options in config file and environment variable
            config_options = helper_functions.check_pet2bids_config(
                "PET2BIDS_DCM2NIIX_OPTIONS"
            )
            env_options = environ.get("PET2BIDS_DCM2NIIX_OPTIONS")

            # Priority: command line > environment variable > config file > default
            if env_options:
                self.dcm2niix_options = env_options
                logger.info(
                    f"Using dcm2niix options from environment variable: {env_options}"
                )
            elif config_options:
                self.dcm2niix_options = config_options
                logger.info(
                    f"Using dcm2niix options from config file: {config_options}"
                )
            else:
                self.dcm2niix_options = "-b y -w 1 -z y"
                logger.debug("Using default dcm2niix options: -b y -w 1 -z y")
        self.file_format = file_format
        # we may want to include additional information to the sidecar, tsv, or json files generated after conversion
        # this variable stores the mapping between output files and a single dicom header used to generate those files
        # to access the dicom header information use the key in self.headers_to_files to access that specific header
        # in self.dicom_headers
        self.headers_to_files = {}
    def cleanup(self):
        """
        Housekeeping if things crash.
        """
        # cleanup tempdirs
        if self._tmp_image_folder is not None:
            self._tmp_image_folder.cleanup()
            self._tmp_image_folder = None

    @staticmethod
    def check_posix():
        check = subprocess.run(
            "dcm2niix -h",
            shell=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if check.returncode == 0:
            dcm2niix_path = (
                subprocess.run("which dcm2niix", shell=True, capture_output=True)
                .stdout.decode("utf-8")
                .strip()
            )
            # check to see if dcm2niix is set in the config file, default to that if it's the case and alert user
            set_in_config = helper_functions.check_pet2bids_config()
            if set_in_config:
                logger.warning(
                    f"dcm2niix found on system path, but dcm2niix path is also set in ~/.pet2bidsconfig."
                    f" Defaulting to dcm2niix path set in config at {set_in_config}"
                )
                dcm2niix_path = set_in_config

        else:
            dcm2niix_path = helper_functions.check_pet2bids_config()

        if not dcm2niix_path:
            # determine if osx or linux
            dcm2niix_path = use_included_binary()

            if not dcm2niix_path:
                pkged = "https://github.com/rordenlab/dcm2niix/releases"
                instructions = "https://github.com/rordenlab/dcm2niix#install"
                no_dcm2niix = f"""Unable to locate Dcm2niix on your system $PATH or using the path specified in
                            $HOME/.pypet2bidsconfig. Installation instructions for dcm2niix can be found here
                            {instructions}
                            and packaged versions can be found at
                            {pkged}
                            Alternatively, you can set the path to dcm2niix in the config file at $HOME/.pet2bidsconfig
                            using the command dcm2niix4pet --set-dcm2niix-path."""
                logger.error(no_dcm2niix)
                dcm2niix_path = None

        return dcm2niix_path

    def check_for_dcm2niix(self):
        """
        Just checks for dcm2niix using the system shell, returns 0 if dcm2niix is present.

        :return: status code of the command dcm2niix -h
        """
        operating_system = system().lower()
        if operating_system != "windows":
            dcm2niix_path = self.check_posix()
            # fall back and check the config file if it's not on the path
            if not dcm2niix_path:
                dcm2niix_path = helper_functions.check_pet2bids_config("DCM2NIIX_PATH")
        elif system().lower() == "windows":
            dcm2niix_path = helper_functions.check_pet2bids_config("DCM2NIIX_PATH")
        else:
            dcm2niix_path = None

        return dcm2niix_path

    def extract_dicom_headers(self, depth=1):
        """
        Opening up files till a dicom is located, then extracting any header information
        to be used during and after the conversion process. This includes patient/subject id,
        as well any additional frame or metadata that's required for conversion.

        :param depth: the number of dicoms to collect per folder, defaults to 1 as it assumes a single sessions worth of
                     dicoms is included per folder.
        :return: dicom header information to self.subject_id and/or self.dicom_header_data
        """
        n = 0
        dicom_headers = {}
        for root, dirs, files in walk(self.image_folder):
            for f in files:
                if n >= depth:
                    break
                dicom_path = Path(join(root, f))
                dicom_header = read_dicom_header(dicom_path)
                if dicom_header is None:
                    continue

                # collect subject/patient id if none is supplied
                if self.subject_id is None:
                    self.subject_id = dicom_header.PatientID

                dicom_headers[dicom_path.name] = dicom_header
                n += 1

        return dicom_headers

    def run_dcm2niix(self):
        """
        This runs dcm2niix and uses the other methods within this class to supplement the sidecar json's produced as
        dcm2niix output.

        :return: the path to the output of dcm2niix and the modified sidecar jsons
        """
        if self.file_format:
            file_format_args = f"-f {self.file_format}"
        else:
            file_format_args = ""
        with TemporaryDirectory(dir=self.tempdir_location) as tempdir:
            tempdir_pathlike = Path(tempdir)
            self.tempdir_location = tempdir_pathlike
            # people use screwy paths, we do this before running dcm2niix to account for that
            image_folder = helper_functions.sanitize_bad_path(self.image_folder)
            cmd = f"{self.dcm2niix_path} {self.dcm2niix_options} {file_format_args} -o {tempdir_pathlike} {image_folder}"
            convert = subprocess.run(cmd, shell=True, capture_output=True)
            self.telemetry_data["dcm2niix"] = {
                "returncode": convert.returncode,
            }
            self.telemetry_data.update(count_output_files(self.tempdir_location))

            if (
                convert.returncode != 0
                or "error" in convert.stderr.decode("utf-8").lower()
            ) and not self.ignore_dcm2niix_errors:
                helper_functions.logger("pypet2bids").warning(
                    "Check output .nii files, dcm2iix returned these errors during conversion:"
                )
                # raise error if missing images is found
                if "missing images" in convert.stderr.decode("utf8").lower():
                    error_message = convert.stderr.decode("utf8").replace("Error:", "")
                    error_message = f"{error_message}for dicoms in {image_folder}"
                    raise FileNotFoundError(error_message)
                if (
                    bytes("Skipping existing file name", "utf-8") not in convert.stdout
                    or convert.stderr
                ):
                    helper_functions.logger("pypet2bids").warning(
                        convert.stderr.decode("utf-8")
                    )
                elif (
                    convert.returncode != 0
                    and bytes("Error: Check sorted order", "utf-8") in convert.stdout
                    or convert.stderr
                ):
                    print(
                        "Possible error with frame order, is this a phillips dicom set?"
                    )
                    helper_functions.logger("pypet2bids").warning(convert.stdout)
                    helper_functions.logger("pypet2bids").warning(convert.stderr)

            # collect contents of the tempdir
            files_created_by_dcm2niix = [
                join(tempdir_pathlike, file) for file in listdir(tempdir_pathlike)
            ]

            # check to see if there are any modalities present that aren't PET
            remove_these_non_pet_files = []
            for json_file in [f for f in files_created_by_dcm2niix if ".json" in f]:
                with open(json_file, "r") as infile:
                    json_data = json.load(infile)
                    if json_data.get("Modality") != "PT":
                        logger.warning(
                            f"Non PET modality found in {json_file}, skipping. Files relating to this json and it's"
                            f"nifti will not be included at the destination folder {self.destination_folder}"
                        )
                        remove_these_non_pet_files.append(json_file)
                        remove_these_non_pet_files.append(
                            json_file.replace(".json", ".nii.gz")
                        )
                        remove_these_non_pet_files.append(
                            json_file.replace(".json", ".nii")
                        )

            # if there are non PET files remove them from files_created_by_dcm2niix
            if remove_these_non_pet_files:
                for file in remove_these_non_pet_files:
                    try:
                        files_created_by_dcm2niix.remove(file)
                    except ValueError:
                        pass

            # make sure destination path exists if not try creating it.
            try:
                if self.destination_path.exists():
                    pass
                elif not self.destination_path.exists() and self.full_file_path_given:
                    self.destination_path.parent.mkdir(parents=True, exist_ok=True)
                else:
                    self.destination_path.mkdir(parents=True, exist_ok=True)
            except FileExistsError:
                pass

            # iterate through created files to supplement sidecar jsons
            for created in sorted(files_created_by_dcm2niix):
                created_path = Path(created)
                if created_path.suffix == ".json":
                    # we want to pair up the headers to the files created in the output directory in case
                    # dcm2niix has created files from multiple sessions
                    matched_dicoms_and_headers = self.match_dicom_header_to_file(
                        destination_path=tempdir_pathlike
                    )

                    # we check to see what's missing from our recommended and required jsons by gathering the
                    # output of check_json silently
                    if self.additional_arguments:
                        check_for_missing = check_json(
                            created_path,
                            silent=True,
                            spreadsheet_metadata=self.spreadsheet_metadata,
                            **self.additional_arguments,
                        )
                    else:
                        check_for_missing = check_json(
                            created_path,
                            silent=True,
                            spreadsheet_metadata=self.spreadsheet_metadata,
                        )

                    # we do our best to extra information from the dicom header and insert these values
                    # into the sidecar json

                    # first do a reverse lookup of the key the json corresponds to
                    lookup = [
                        key
                        for key, value in matched_dicoms_and_headers.items()
                        if str(created_path) in value
                    ]
                    if lookup:
                        dicom_header = self.dicom_headers[lookup[0]]

                        update_json_with_dicom_value(
                            created_path,
                            check_for_missing,
                            dicom_header,
                            dicom2bids_json=metadata_dictionaries["dicom2bids"],
                            silent=False,
                            ezbids=self.ezbids,
                            **self.additional_arguments,
                        )

                        dcm2niix_json = JsonMAJ(
                            json_path=str(created_path), bids_null=True
                        )
                        frame_times = dcm2niix_json.get("FrameTimesStart")
                        num_frames = (
                            len(frame_times)
                            if isinstance(frame_times, list)
                            else 1
                        )
                        matching_headers = None
                        for json_field, dicom_field in (
                            ("DecayCorrectionFactor", "DecayFactor"),
                            ("ScatterFraction", "ScatterFractionFactor"),
                        ):
                            existing = dcm2niix_json.get(json_field)
                            if isinstance(existing, list) and len(existing) == num_frames:
                                continue

                            if matching_headers is None:
                                series_uid = str(dicom_header.SeriesInstanceUID)
                                if self.make_no_mistakes:
                                    if self.frame_headers is None:
                                        input_files = sort_dicom_files(
                                            path
                                            for path in self.image_folder.rglob("*")
                                            if path.is_file()
                                        )
                                        frames, skipped = read_dicom_frames(input_files)
                                        self.frame_headers = reduce_dicom_frames(frames)
                                        if skipped:
                                            logger.debug(
                                                "Skipped %d non-DICOM or unreadable input files.",
                                                skipped,
                                            )
                                    matching_headers = [
                                        header
                                        for header in self.frame_headers
                                        if str(
                                            getattr(header, "SeriesInstanceUID", "")
                                        )
                                        == series_uid
                                    ]
                                else:
                                    try:
                                        nifti_path = created_path.with_suffix(".nii")
                                        if not nifti_path.exists():
                                            nifti_path = Path(str(nifti_path) + ".gz")
                                        shape = nibabel.load(nifti_path).shape
                                        if len(shape) < 3:
                                            raise ValueError(
                                                f"expected a 3D or 4D NIfTI, got {shape}"
                                            )
                                        nifti_frames = shape[3] if len(shape) > 3 else 1
                                        if nifti_frames != num_frames:
                                            raise ValueError(
                                                f"NIfTI has {nifti_frames} frames but JSON "
                                                f"has {num_frames}"
                                            )

                                        source_folder = Path(dicom_header.filename).parent
                                        input_files = [
                                            path
                                            for path in source_folder.iterdir()
                                            if path.is_file()
                                            and (
                                                path.suffix.lower()
                                                in (".dcm", ".ima", ".img")
                                                or "." not in path.name
                                            )
                                        ]
                                        ordered_paths = sort_dicom_files(
                                            input_files, method="name"
                                        )
                                        matching_headers = read_sampled_dicom_frames(
                                            ordered_paths,
                                            num_frames=num_frames,
                                            num_slices=shape[2],
                                            series_uid=series_uid,
                                        )
                                    except (
                                        nibabel.filebasedimages.ImageFileError,
                                        OSError,
                                        ValueError,
                                    ) as error:
                                        matching_headers = []
                                        logger.warning(
                                            "Fast scatter/decay recovery failed: %s. "
                                            "Rerun with --make-no-mistakes.",
                                            error,
                                        )

                            values = [
                                float(header.get(dicom_field))
                                for header in matching_headers
                                if header.get(dicom_field) is not None
                            ]
                            if len(values) == num_frames:
                                dcm2niix_json.update({json_field: values})
                            else:
                                logger.warning(
                                    "Found %d %s values for %d frames; leaving the "
                                    "dcm2niix value unchanged.",
                                    len(values),
                                    json_field,
                                    num_frames,
                                )

                    # if we have entities in our metadata spreadsheet that we've used we update
                    if self.spreadsheet_metadata.get("nifti_json", None):
                        update_json = JsonMAJ(
                            json_path=str(created),
                            update_values=self.spreadsheet_metadata["nifti_json"],
                            bids_null=True,
                        )
                        update_json.update()

                    # check to see if frame duration is a single value, if so convert it to list
                    update_json = JsonMAJ(json_path=str(created), bids_null=True)

                    # there are some additional updates that depend on some PET BIDS logic that we do next, since these
                    # updates depend on both information provided via the sidecar json and/or information provided via
                    # additional arguments we run this step after updating the sidecar with those additional user
                    # arguments

                    sidecar_json = JsonMAJ(
                        json_path=str(created),
                        bids_null=True,
                        update_values=self.additional_arguments,
                    )  # load all supplied and now written sidecar data in

                    sidecar_json.update()

                    # should be list/array types in the json
                    should_be_array = [
                        "FrameDuration",
                        "FrameTimesStart",
                        "ReconFilterSize",
                    ]

                    for should in should_be_array:
                        should_value = update_json.get(should)
                        if should_value and type(should_value) is not list:
                            update_json.update({should: [should_value]})

                    check_frame_timing(created)

                    # next we check to see if any of the additional user supplied arguments (kwargs) correspond to
                    # any of the missing tags in our sidecars
                    if self.additional_arguments:
                        update_json = JsonMAJ(
                            json_path=str(created),
                            update_values=self.additional_arguments,
                            bids_null=True,
                        )
                        update_json.update()

                    # check to see if convolution kernel is present
                    sidecar_json = JsonMAJ(json_path=str(created), bids_null=True)
                    recon_filter_size = sidecar_json.get("ReconFilterSize")
                    recon_filter_type = sidecar_json.get("ReconFilterType")
                    convolution_kernel = sidecar_json.get("ConvolutionKernel")
                    if convolution_kernel:
                        sidecar_json.remove("ConvolutionKernel")

                    if not (recon_filter_type and recon_filter_size) and convolution_kernel:
                        # collect filter size from convolution kernel
                        recon_filter_size = ""
                        if re.search(
                            r"\d+.\d+", convolution_kernel
                        ):
                            try:
                                recon_filter_size = re.search(
                                    r"\d+.\d*",
                                    convolution_kernel,
                                )[0]
                                recon_filter_size = float(recon_filter_size)
                            except ValueError:
                                # If float conversion fails, try splitting and take first part
                                match_str = re.search(
                                    r"\d+.\d*",
                                    convolution_kernel,
                                )[0]
                                recon_filter_size = float(match_str.split()[0])
                            sidecar_json.update(
                                {"ReconFilterSize": float(recon_filter_size)}
                            )
                        # collect just the filter type by popping out the filter size if it exists
                        recon_filter_type = re.sub(
                            str(recon_filter_size),
                            "",
                            convolution_kernel,
                        )
                        # further sanitize the recon filter type string
                        recon_filter_type = re.sub(
                            r"[^a-zA-Z0-9]", " ", recon_filter_type
                        )
                        recon_filter_type = re.sub(r" +", " ", recon_filter_type)

                        # update the json
                        sidecar_json.update({"ReconFilterType": recon_filter_type})

                    # check the input args again as our logic is applied after parsing user inputs
                    if self.additional_arguments:
                        recon_filter_user_input = {
                            "ReconFilterSize": self.additional_arguments.get(
                                "ReconFilterSize", None
                            ),
                            "ReconFilterType": self.additional_arguments.get(
                                "ReconFilterType", None
                            ),
                        }
                        for key, value in recon_filter_user_input.items():
                            if value:
                                sidecar_json.update({key: value})
                    else:
                        pass

                    # tag json with additional conversion software
                    conversion_software = sidecar_json.get("ConversionSoftware")
                    conversion_software_version = sidecar_json.get(
                        "ConversionSoftwareVersion"
                    )

                    sidecar_json.update(
                        {"ConversionSoftware": [conversion_software, "pypet2bids"]}
                    )
                    sidecar_json.update(
                        {
                            "ConversionSoftwareVersion": [
                                conversion_software_version,
                                helper_functions.get_version(),
                            ]
                        }
                    )

                    # if this looks familiar, that's because it is, we re-run this to override any changes
                    # made by this software as the input provided by the user is "the correct input"
                    sidecar_json.update(self.spreadsheet_metadata.get("nifti_json", {}))
                    sidecar_json.update(self.additional_arguments)
                    sidecar_json.update(check_meta_radio_inputs(sidecar_json.json_data))
                    sidecar_json.remove("MolecularWeight", "MolecularWeightUnits")

                    # set ModeOfAdministration to lower case
                    if sidecar_json.get("ModeOfAdministration"):
                        sidecar_json.update(
                            {
                                "ModeOfAdministration": sidecar_json.get(
                                    "ModeOfAdministration"
                                ).lower()
                            }
                        )

                    # this is mostly for ezBIDS, but it helps us to make better use of the series description that
                    # dcm2niix generates by default for PET imaging
                    collect_these_fields = {
                        "ProtocolName": "",
                        "SeriesDescription": "",
                        "TracerName": "trc",
                        "InjectedRadioactivity": "",
                        "InjectedRadioactivityUnits": "",
                        "ReconMethodName": "rec",
                        "TimeZero": "",
                    }
                    collection_of_fields = {}
                    for field, entity_string in collect_these_fields.items():
                        if sidecar_json.get(field):
                            # if there's a shortened entity string for the field use that
                            if entity_string != "":
                                collection_of_fields[entity_string] = sidecar_json.get(
                                    field
                                )
                            else:
                                collection_of_fields[field] = sidecar_json.get(field)

                    if self.session_id:
                        collection_of_fields["ses"] = self.session_id

                    if self.ezbids:
                        hash_string = helper_functions.hash_fields(
                            **collection_of_fields
                        )
                        sidecar_json.update({"SeriesDescription": hash_string})

                # if there's a subject id rename the output file to use it
                if self.subject_id:
                    if "nii.gz" in created_path.name:
                        suffix = ".nii.gz"
                    else:
                        suffix = created_path.suffix
                    if self.session_id:
                        session_id = "_" + self.session_id
                    else:
                        session_id = ""

                    if self.task:
                        task = "_" + self.task
                    else:
                        task = ""

                    if self.tracer:
                        trc = "_" + self.tracer
                    elif not self.tracer and sidecar_json.get("TracerName"):
                        trc = "_trc-" + re.sub(r"[^a-zA-Z0-9]", "", sidecar_json.get("TracerName"))
                    else:
                        trc = ""

                    if self.reconstruction_method:
                        rec = "_" + self.reconstruction_method
                    else:
                        rec = ""

                    if self.run_id:
                        run = "_" + self.run_id
                    else:
                        run = ""

                    if self.full_file_path_given:
                        new_path = self.destination_path.with_suffix(suffix)
                        self.destination_folder = self.destination_path.parent
                    else:
                        new_path = self.destination_path / Path(
                            self.subject_id
                            + session_id
                            + task
                            + trc
                            + rec
                            + run
                            + "_pet"
                            + suffix
                        )

                    try:
                        new_path.parent.mkdir(parents=True, exist_ok=True)
                    except FileExistsError:
                        pass

                elif not self.subject_id:
                    new_path = Path(join(self.destination_path, created_path.name))

                self.new_file_name_with_entities = new_path

                shutil.move(src=created, dst=new_path)

                if created_path.suffix == ".json":
                    # Report metadata still missing after every available source
                    # has been applied to the final sidecar.
                    check_json(
                        new_path,
                        silent=self.silent,
                        recommended=self.verbose,
                        logger_name="pypet2bids",
                    )

            return self.destination_path

    def post_dcm2niix(self):
        # TODO add logic to handle blood tsv recording manual vs automatic
        # for now we will just assume that if the user supplied a blood tsv then it is manual
        recording_entity = "_recording-manual"

        if "_pet" in self.new_file_name_with_entities.name:
            if (
                self.new_file_name_with_entities.suffix == ".gz"
                and len(self.new_file_name_with_entities.suffixes) > 1
            ):
                self.new_file_name_with_entities = (
                    self.new_file_name_with_entities.with_suffix("").with_suffix("")
                )

            blood_file_name = self.new_file_name_with_entities.stem.replace(
                "_pet", recording_entity + "_blood"
            )
        else:
            blood_file_name = (
                self.new_file_name_with_entities.stem + recording_entity + "_blood"
            )

        if self.spreadsheet_metadata.get("blood_tsv", {}) != {}:
            blood_tsv_data = self.spreadsheet_metadata.get("blood_tsv")
            if type(blood_tsv_data) is pd.DataFrame or type(blood_tsv_data) is dict:
                if type(blood_tsv_data) is dict:
                    blood_tsv_data = pd.DataFrame(blood_tsv_data)

                # remove any empty rows
                blood_tsv_data = helper_functions.remove_zero_rows(blood_tsv_data)

                # write out blood_tsv using pandas csv write
                blood_tsv_data.to_csv(
                    join(self.destination_folder, blood_file_name + ".tsv"),
                    sep="\t",
                    index=False,
                )

            elif type(blood_tsv_data) is str:
                # write out with write
                with open(
                    join(self.destination_folder, blood_file_name + ".tsv"), "w"
                ) as outfile:
                    outfile.writelines(blood_tsv_data)
            else:
                raise (
                    f"blood_tsv dictionary is incorrect type {type(blood_tsv_data)}, must be type: "
                    f"pandas.DataFrame or str"
                )

        # if there's blood data in the tsv then write out the sidecar file too
        if (
            self.spreadsheet_metadata.get("blood_json", {}) != {}
            and self.spreadsheet_metadata.get("blood_tsv", {}) != {}
        ):
            blood_json_data = self.spreadsheet_metadata.get("blood_json")
            if type(blood_json_data) is dict:
                # write out to file with json dump
                pass
            elif type(blood_json_data) is str:
                # write out to file with json dumps
                blood_json_data = json.loads(blood_json_data)
            else:
                raise (
                    f"blood_json dictionary is incorrect type {type(blood_json_data)}, must be type: dict or str"
                    f"pandas.DataFrame or str"
                )

            with open(
                join(self.destination_folder, blood_file_name + ".json"), "w"
            ) as outfile:
                json.dump(blood_json_data, outfile, indent=4)

    def convert(self):
        # check the size of out the output folder
        before_output_files = {}
        try:
            self.run_dcm2niix()
            self.post_dcm2niix()
            self.telemetry_data["returncode"] = 0
        except Exception as exc:
            self.telemetry_data["returncode"] = 1
            raise
        finally:   # if telemetry isn't disabled we send a telemetry event to the pypet2bids server
            if telemetry_enabled():
                # count the number of files
                self.telemetry_data.update(count_input_files(self.image_folder))
                # record if a blood tsv and json file were created
                if self.spreadsheet_metadata.get("blood_tsv", {}) != {}:
                    self.telemetry_data["blood_tsv"] = True
                else:
                    self.telemetry_data["blood_tsv"] = False
                # record if a metadata spreadsheet was used
                if self.metadata_path:
                    self.telemetry_data["metadata_spreadsheet_used"] = True
                else:
                    self.telemetry_data["metadata_spreadsheet_used"] = False

                self.telemetry_data["InputType"] = "DICOM"

                send_telemetry(self.telemetry_data)

    def match_dicom_header_to_file(self, destination_path=None):
        """
        Matches a dicom header to a nifti or json file produced by dcm2niix, this is run after dcm2niix converts the
        input dicoms into nifti's and json's.

        :param destination_path: the path dcm2niix generated files are placed at, collected during class instantiation

        :return: a dictionary of headers matched to nifti and json file names
        """
        if not destination_path:
            destination_path = self.destination_path
        # first collect all the files in the output directory
        output_files = [
            join(destination_path, output_file)
            for output_file in listdir(destination_path)
        ]

        # create empty dictionary to store pairings
        headers_to_files = {}

        # collect study date and time from header
        for each in self.dicom_headers:
            header_study_date = self.dicom_headers[each].StudyDate
            header_acquisition_time = str(
                round(float(self.dicom_headers[each].StudyTime))
            )
            if len(header_acquisition_time) < 6:
                header_acquisition_time = (
                    6 - len(header_acquisition_time)
                ) * "0" + header_acquisition_time

            header_date_time = dicom_datetime_to_dcm2niix_time(
                date=header_study_date, time=header_acquisition_time
            )

            for output_file in output_files:
                if header_date_time in output_file:
                    try:
                        headers_to_files[each].append(output_file)
                    except KeyError:
                        headers_to_files[each] = [output_file]
        return headers_to_files

    def extract_metadata(self):
        """
        Opens up a metadata file and reads it into a pandas dataframe
        :return: a pd dataframe object
        """
        # collect metadata from spreadsheet
        metadata_extension = Path(self.metadata_path).suffix
        self.open_meta_data(metadata_extension)

    def open_meta_data(self, extension):
        """
        Opens a text metadata file with the pandas method most appropriate for doing so based on the metadata
        file's extension.
        :param extension: The extension of the file
        :return: a pandas dataframe representation of the spreadsheet/metadatafile
        """
        methods = {"excel": pd.read_excel, "csv": pd.read_csv}

        if "xls" in extension:
            proper_method = "excel"
        else:
            proper_method = extension

        try:
            use_me_to_read = methods.get(proper_method, None)
            self.metadata_dataframe = use_me_to_read(self.metadata_path)
        except IOError as err:
            raise err(f"Problem opening {self.metadata_path}")


epilog = textwrap.dedent(
    """

    example usage:

    dcm2niix4pet folder_with_pet_dicoms/ --destination-path sub-ValidBidSSubject/pet # the simplest conversion
    dcm2niix4pet folder_with_pet_dicoms/ --destination-path sub-ValidBidsSubject/pet --metadata-path metadata.xlsx \
    # use with an input spreadsheet
    dcm2niix4pet folder_with_pet_dicoms/ --destination-path sub-ValidBidsSubject/pet --dcm2niix-options -v y -w 1 -z y \
    # use with custom dcm2niix options
    dcm2niix4pet --set-dcm2niix-options '-v y -w 1 -z y' \
    # set default dcm2niix options in config file

"""
)


def cli():
    """
    Collects arguments used to initiate a Dcm2niix4PET class, collects the following arguments from the user.

    :param folder: folder containing imaging data, no flag required
    :param -m, --metadata-path: path to PET metadata spreadsheet
    :param -d, --destination-path: path to place outputfiles post conversion from dicom to nifti + json
    :return: arguments collected from argument parser
    """
    parser = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=epilog,
        description="Given a set of PET dicoms and additional metadata dcm2niix converts "
        "them to BIDS compliant nifti (using dcm2niix), json, and tsv files.",
    )
    parser.add_argument(
        "folder", nargs="?", type=str, help="Folder path containing imaging data"
    )
    parser.add_argument(
        "--metadata-path",
        "-m",
        type=str,
        default=None,
        const="",
        nargs="?",
        help="Path to metadata file for scan",
    )
    parser.add_argument(
        "--destination-path",
        "-d",
        type=str,
        default=None,
        help="Destination path to send converted imaging and metadata files to. If subject id and "
        "session id is included in the path files created by dcm2niix4pet will be named as such. "
        "e.g. sub-NDAR123/ses-ABCD/pet will yield fields named sub-NDAR123_ses-ABCD_*. If "
        + "omitted defaults to using the path supplied to folder path. If destination path "
        + "doesn't exist an attempt to create it will be made.",
        required=False,
    )
    parser.add_argument(
        "--tempdir",
        type=str,
        default=None,
        help="User-specified tempdir location (overrides default system tempfile default)",
        required=False,
    )
    parser.add_argument(
        "--kwargs",
        "-k",
        nargs="*",
        action=helper_functions.ParseKwargs,
        default={},
        help="Include additional values in the nifti sidecar json or override values extracted from "
        'the supplied nifti. e.g. including `--kwargs TimeZero="12:12:12"` would override the '
        "calculated TimeZero. Any number of additional arguments can be supplied after --kwargs "
        "e.g. `--kwargs BidsVariable1=1 BidsVariable2=2` etc etc."
        "Note: the value portion of the argument (right side of the equal's sign) should always"
        'be surrounded by double quotes BidsVarQuoted="[0, 1 , 3]"',
    )
    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument(
        "--silent",
        "-s",
        action="store_true",
        default=False,
        help="Hide all log output",
    )
    output_group.add_argument(
        "--verbose",
        action="store_true",
        default=False,
        help="Show informational, warning, and debug output, including missing recommended metadata",
    )
    parser.add_argument(
        "--show-examples",
        "-E",
        "--HELP",
        "-H",
        help="Shows example usage of this cli.",
        action="store_true",
    )

    parser.add_argument(
        "--set-dcm2niix-path",
        help="Provide a path to a dcm2niix install/exe, writes path to config "
        f"file {Path.home()}/.pet2bidsconfig under the variable "
        f"DCM2NIIX_PATH",
        type=pathlib.Path,
    )
    parser.add_argument(
        "--set-dcm2niix-options",
        help="Provide dcm2niix options to be used as defaults, writes to config "
        f"file {Path.home()}/.pet2bidsconfig under the variable "
        f"PET2BIDS_DCM2NIIX_OPTIONS. Example: --set-dcm2niix-options '-v y -w 1 -z y'",
        type=str,
    )
    parser.add_argument(
        "--set-default-metadata-json",
        help="Provide a path to a default metadata file json file."
        "This file will be used to fill in missing metadata not"
        "contained within dicom headers or spreadsheet metadata."
        "Sets given path to DEFAULT_METADATA_JSON var in "
        f"{Path.home()}/.pet2bidsconfig",
    )
    parser.add_argument(
        "--trc",
        "--tracer",
        type=str,
        default="",
        help="Provide a tracer name to be used in the output file name",
    )
    parser.add_argument(
        "--run",
        type=str,
        default="",
        help="Provide a run id to be used in the output file name",
    )
    parser.add_argument(
        "--rec",
        type=str,
        default="",
        help="Provide a reconstruction method to be used in the output file name",
    )
    parser.add_argument(
        "--version",
        "-v",
        action="version",
        version=f"{helper_functions.get_version()}",
    )
    parser.add_argument(
        "--notrack",
        "--no-track",
        action="store_true",
        default=False,
        help="Opt-out of sending tracking information of this run to the PET2BIDS developers. "
        "This information helps to improve PET2BIDS and provides an indicator of real world "
        "usage crucial for obtaining funding.",
    )
    parser.add_argument(
        "--ezbids",
        action="store_true",
        default=False,
        help="Add fields to json output that are useful for ezBIDS or other conversion software. This will de-anonymize"
        " pet2bids output and add AcquisitionDate an AcquisitionTime into the output json.",
    )
    parser.add_argument(
        "--ignore-dcm2niix-errors",
        action="store_true",
        default=False,
        help="Accept any NifTi produced by dcm2niix even if it contains errors. This flag should only be used for "
        "batch processing and only if you're performing robust QC after the fact.",
    )
    parser.add_argument(
        "--make-no-mistakes",
        action="store_true",
        help="Read every DICOM header and group files using frame metadata when "
        "recovering scatter and decay factors.",
    )
    parser.add_argument(
        "--dcm2niix-options",
        nargs="*",
        default=[],
        help="Additional dcm2niix options to pass through. Use the same format as dcm2niix command line. "
        "Note: -f flag and its value will be filtered out as file format is handled separately. "
        "You can also set default options using --set-dcm2niix-options or the PET2BIDS_DCM2NIIX_OPTIONS environment variable. "
        "Example: --dcm2niix-options -v y -w 1 -z y",
    )
    return parser


example1 = textwrap.dedent(
    """

Usage examples are below, the first being the most brutish way of making dcm2niix4pet to pass through the
BIDS validator (with no errors, removing all warnings is left to the user as an exercise) see:

example 1 (Passing PET metadata via the --kwargs argument):

    # Note `#` denotes a comment
    # dcm2niix4pet is called with the following arguments

    # folder -> GeneralElectricSignaPETMR-NIMH/
    # destination-path -> sub-GeneralElectricSignaPETMRINIMH/pet
    # kwargs -> a bunch of key pair arguments spaced 1 space apart with the values surrounded by double quotes

    dcm2niix4pet GeneralElectricSignaPETMR-NIMH/ --destination-path sub-GeneralElectricSignaPETMRNIMH/pet
    --kwargs TimeZero="14:08:45" Manufacturer="GE MEDICAL SYSTEMS" ManufacturersModelName="SIGNA PET/MR"
    InstitutionName="NIH Clinical Center, USA" BodyPart="Phantom" Units="Bq/mL" TracerName="Gallium citrate"
    TracerRadionuclide="Germanium68" InjectedRadioactivity=1 SpecificRadioactivity=23423.75
    ModeOfAdministration="infusion" FrameTimesStart=0
    AcquisitionMode="list mode" ImageDecayCorrected="False" FrameTimesStart="[0]" ImageDecayCorrectionTime=0
    ReconMethodParameterValues="[1, 1]" ReconFilterType="n/a" ReconFilterSize=1

    # The output of the above command (given some GE phantoms from the NIMH) can be seen below with tree

    tree sub-GeneralElectricSignaPETMRNIMH
    sub-GeneralElectricSignaPETMRNIMH
    └── pet
        ├── sub-GeneralElectricSignaPETMRNIMH_pet.json
        └── sub-GeneralElectricSignaPETMRNIMH_pet.nii.gz

    # Further, when we examine the json output file we can see that all of our metadata supplied via kwargs was written
    # into the sidecar json

    cat sub-GeneralElectricSignalPETMRNIMH/pet/sub-GeneralElectricSignaPETMRNIMH_pet.json
    {
        "Modality": "PT",
        "Manufacturer": "GE MEDICAL SYSTEMS",
        "ManufacturersModelName": "SIGNA PET/MR",
        "InstitutionName": "NIH Clinical Center, USA",
        "StationName": "PETMR",
        "PatientPosition": "HFS",
        "SoftwareVersions": "61.00",
        "SeriesDescription": "PET Scan for VQC Verification",
        "ProtocolName": "PET Scan for VQC Verification",
        "ImageType": [
            "ORIGINAL",
            "PRIMARY"
        ],
        "SeriesNumber": 2,
        "Radiopharmaceutical": "Germanium",
        "RadionuclidePositronFraction": 0.891,
        "RadionuclideHalfLife": 23410100.0,
        "Units": "Bq/mL",
        "DecayCorrection": "NONE",
        "AttenuationCorrectionMethod": "NONE, 0.000000 cm-1,",
        "SliceThickness": 2.78,
        "ImageOrientationPatientDICOM": [
            1,
            0,
            0,
            0,
            1,
            0
        ],
        "ConversionSoftware": [
            "dcm2niix",
            "pypet2bids"
        ],
        "ConversionSoftwareVersion": [
            "v1.0.20220720",
            "1.0.2"
        ],
        "FrameDuration": [
            98000
        ],
        "ReconMethodName": "VPFX",
        "ReconMethodParameterUnits": [
            "none",
            "none"
        ],
        "ReconMethodParameterLabels": [
            "subsets",
            "iterations"
        ],
        "ReconMethodParameterValues": [
            1,
            1
        ],
        "AttenuationCorrection": "NONE, 0.000000 cm-1,",
        "TimeZero": "14:08:45",
        "ScanStart": 0,
        "InjectionStart": 0,
        "TracerRadionuclide": "Germanium68",
        "BodyPart": "Phantom",
        "TracerName": "Gallium citrate",
        "InjectedRadioactivity": 1,
        "SpecificRadioactivity": 23423.75,
        "ModeOfAdministration": "infusion",
        "FrameTimesStart": [
            0
        ],
        "AcquisitionMode": "list mode",
        "ImageDecayCorrected": false,
        "ImageDecayCorrectionTime": 0,
        "ReconFilterType": "n/a",
        "ReconFilterSize": 1,
        "InjectedRadioactivityUnits": "MBq",
        "SpecificRadioactivityUnits": "Bq/g",
        "InjectedMass": "n/a",
        "InjectedMassUnits": "n/a"
        }"""
)


def main():
    """
    Executes cli() and uses Dcm2niix4PET class to convert a folder containing dicoms into nifti + json.

    :return: None
    """

    # collect args
    cli_parser = cli()

    if len(sys.argv) == 1:
        cli_parser.print_usage()
        print(f"version: {helper_functions.get_version()}")
        sys.exit(1)
    else:
        cli_args = cli_parser.parse_args()

    if cli_args.silent:
        logger.disabled = True

    if cli_args.show_examples:
        print(example1)
        sys.exit(0)

    if cli_args.set_dcm2niix_path:
        helper_functions.modify_config_file("DCM2NIIX_PATH", cli_args.set_dcm2niix_path)
        sys.exit(0)

    if cli_args.set_dcm2niix_options:
        helper_functions.modify_config_file(
            "PET2BIDS_DCM2NIIX_OPTIONS", cli_args.set_dcm2niix_options
        )
        sys.exit(0)

    if cli_args.set_default_metadata_json:
        helper_functions.modify_config_file(
            "DEFAULT_METADATA_JSON", cli_args.set_default_metadata_json
        )
        sys.exit(0)
    if cli_args.notrack:
        environ["PET2BIDS_TELEMETRY_ENABLED"] = "False"

    if cli_args.folder:
        # instantiate class
        converter = Dcm2niix4PET(
            image_folder=helper_functions.expand_path(cli_args.folder),
            destination_path=helper_functions.expand_path(cli_args.destination_path),
            metadata_path=helper_functions.expand_path(cli_args.metadata_path),
            additional_arguments=cli_args.kwargs,
            dcm2niix_options=(
                " ".join(cli_args.dcm2niix_options) if cli_args.dcm2niix_options else ""
            ),
            tempdir_location=cli_args.tempdir,
            silent=cli_args.silent,
            verbose=cli_args.verbose,
            ezbids=cli_args.ezbids,
            ignore_dcm2niix_errors=cli_args.ignore_dcm2niix_errors,
            make_no_mistakes=cli_args.make_no_mistakes,
        )

        if cli_args.trc:
            converter.tracer = "trc-" + cli_args.trc
        if cli_args.run:
            converter.run_id = "run-" + cli_args.run
        if cli_args.rec:
            converter.reconstruction_method = "rec-" + cli_args.rec

        converter.convert()
    else:
        print(
            "folder is a required argument for running dcm2niix, see -h for more detailed usage."
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
