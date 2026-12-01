# pylint: disable=too-many-lines

from __future__ import annotations

import base64
import contextlib
import hashlib
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from importlib.metadata import distribution, version
from pathlib import Path

import duckdb
import idc_index_data
import pandas as pd
import platformdirs
import psutil
import requests
from idc_index_data import INDEX_METADATA
from packaging.version import Version
from tqdm import tqdm

aws_endpoint_url = "https://s3.amazonaws.com"
gcp_endpoint_url = "https://storage.googleapis.com"

# Bucket that idc-index-data releases upload their index files to, under
# <version>/release_artifacts/
INDEX_BUCKET_URL = f"{gcp_endpoint_url}/idc-index-data-artifacts"

logging.basicConfig(format="%(asctime)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)


class IDCClientIndexVerificationError(Exception):
    """Exception raised when a downloaded index cannot be verified against its hash."""


def _md5_from_goog_hash(header: str | None) -> str | None:
    """Return the base64-encoded MD5 from an ``x-goog-hash`` header, or None.

    GCS sends one ``x-goog-hash`` header per hash type, and requests joins them
    with commas, e.g. ``crc32c=KnHoBA==, md5=lrIsHSsj96Kt05YNQqW3qA==``.
    """
    if not header:
        return None
    for part in header.split(","):
        name, _, value = part.strip().partition("=")
        if name == "md5":
            return value
    return None


def _download_verified(url: str, dest: str, timeout: float = 30) -> None:
    """Download ``url`` to ``dest`` and check it against the MD5 that GCS reports.

    The response is streamed to a temporary file in the destination directory,
    which is moved into place only after its MD5 matches. ``dest`` therefore
    never holds a partial or unverified file.

    Raises:
        requests.HTTPError: if the server returns an error status.
        IDCClientIndexVerificationError: if the server reports no MD5, or the
            downloaded bytes do not match it.
    """
    dest_dir = os.path.dirname(dest)
    os.makedirs(dest_dir, exist_ok=True)
    with requests.get(url, stream=True, timeout=timeout) as response:
        response.raise_for_status()
        expected_md5 = _md5_from_goog_hash(response.headers.get("x-goog-hash"))
        if expected_md5 is None:
            msg = f"Server reported no MD5 hash for {url}, so the download cannot be verified."
            raise IDCClientIndexVerificationError(msg)
        # usedforsecurity=False lets this run where OpenSSL is in FIPS mode
        md5 = hashlib.md5(usedforsecurity=False)
        # Not tempfile.mkstemp: it creates files with mode 0600 regardless of umask
        tmp_path = os.path.join(
            dest_dir, f".{os.path.basename(dest)}.{secrets.token_hex(8)}.part"
        )
        try:
            with open(tmp_path, "xb") as tmp_file:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    md5.update(chunk)
                    tmp_file.write(chunk)
            actual_md5 = base64.b64encode(md5.digest()).decode("ascii")
            if actual_md5 != expected_md5:
                msg = (
                    f"MD5 of the file downloaded from {url} is {actual_md5}, "
                    f"but the server reported {expected_md5}."
                )
                raise IDCClientIndexVerificationError(msg)
            Path(tmp_path).replace(dest)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.remove(tmp_path)
            raise


class IDCClientInsufficientDiskSpaceError(Exception):
    """Exception raised when there is insufficient disk space for download."""

    def __init__(
        self, disk_space_needed: str, disk_space_available: str, message: str = None
    ):
        """Initialize the exception.

        Args:
            disk_space_needed: Human-readable string of disk space needed.
            disk_space_available: Human-readable string of disk space available.
            message: Optional custom message. If not provided, a default message is used.
        """
        self.disk_space_needed = disk_space_needed
        self.disk_space_available = disk_space_available
        if message is None:
            message = (
                f"Insufficient disk space. "
                f"Need {disk_space_needed}, but only {disk_space_available} available."
            )
        self.message = message
        super().__init__(self.message)


class IDCClient:
    # Default download hierarchy template
    DOWNLOAD_HIERARCHY_DEFAULT = (
        "%collection_id/%PatientID/%StudyInstanceUID/%Modality_%SeriesInstanceUID"
    )

    # Defined citation formats that can be passed to the citations request methods
    # see acceptable values at https://citation.crosscite.org/docs.html#sec-4
    CITATION_FORMAT_APA = "text/x-bibliography; style=apa; locale=en-US"
    CITATION_FORMAT_TURTLE = "text/turtle"
    CITATION_FORMAT_JSON = "application/vnd.citationstyles.csl+json"
    CITATION_FORMAT_BIBTEX = "application/x-bibtex"

    # Singleton pattern
    # NOTE: In the future, one may want to use multiple clients e.g. for sub-datasets so a attribute-singleton as shown below seems a better option.
    # _instance: IDCClient
    # def __new__(cls):
    #     if not hasattr(cls, "_instance") or getattr(cls, "_instance") is None:
    #         instance = super(IDCClient, cls).__new__(cls)
    #         setattr(cls, "_instance", instance)
    #     return cls._instance

    _client: IDCClient

    @classmethod
    def client(cls) -> IDCClient:
        if not hasattr(cls, "_client") or getattr(cls, "_client") is None:
            setattr(cls, "_client", IDCClient())

        return cls._client

    def __init__(self):
        # Read main index file
        file_path = idc_index_data.IDC_INDEX_PARQUET_FILEPATH
        logger.debug(f"Reading index file v{idc_index_data.__version__}")
        self.index = pd.read_parquet(file_path)

        # initialize crdc_series_uuid for the index
        # TODO: in the future, after https://github.com/ImagingDataCommons/idc-index/pull/113
        # is merged (to minimize disruption), it will make more sense to change
        # idc-index-data to separate bucket from crdc_series_uuid, add support for GCP,
        # and consequently simplify the code here
        self.index["crdc_series_uuid"] = (
            self.index["series_aws_url"].str.split("/").str[3]
        )

        self.prior_versions_index_path = (
            idc_index_data.PRIOR_VERSIONS_INDEX_PARQUET_FILEPATH
        )
        file_path = idc_index_data.PRIOR_VERSIONS_INDEX_PARQUET_FILEPATH

        self.prior_versions_index = pd.read_parquet(file_path)

        # self.index = self.index.astype(str).replace("nan", "")
        self.index["series_size_MB"] = self.index["series_size_MB"].astype(float)
        self.collection_summary = self.index.groupby("collection_id").agg(
            {"Modality": pd.Series.unique, "series_size_MB": "sum"}
        )

        self.idc_version = f"v{Version(idc_index_data.__version__).major}"

        # since indices can change between versions, we need to store them in a versioned directory
        self.indices_data_dir = platformdirs.user_data_dir(
            "idc_index_data", "IDC", version=version("idc-index-data")
        )
        # these are the items that are fetched from IDC release assets (e.g., clinical data files)
        self.idc_data_dir = platformdirs.user_data_dir(
            "IDC", "IDC", version=self.idc_version
        )
        self.clinical_data_dir = None

        # Initialize indices overview with automatic discovery
        self.indices_overview = self._discover_available_indices()

        # These will point to the dataframes containing the respective indices, once installed
        # Initialize as None to allow checking before they are fetched
        self.sm_index = None
        self.sm_instance_index = None
        self.clinical_index = None

        # Lookup s5cmd
        self.s5cmdPath = shutil.which("s5cmd")
        if self.s5cmdPath is None:
            # Workaround to support environment without a properly setup PATH
            # See https://github.com/Slicer/Slicer/pull/7587
            logger.debug("Falling back to looking up s5cmd along side the package")
            for script in distribution("s5cmd").files:
                if str(script).startswith("s5cmd/bin/s5cmd"):
                    self.s5cmdPath = script.locate().resolve(strict=True)
                    break
        if self.s5cmdPath is None:
            raise FileNotFoundError(
                "s5cmd executable not found. Please install s5cmd from https://github.com/peak/s5cmd#installation"
            )
        self.s5cmdPath = str(self.s5cmdPath)
        logger.debug(f"Found s5cmd executable: {self.s5cmdPath}")
        # ... and check it can be executed
        subprocess.check_call([self.s5cmdPath, "--help"], stdout=subprocess.DEVNULL)

        # Create DuckDB connection for sql_query method
        self._duckdb_conn = duckdb.connect()

    def _discover_available_indices(self, refresh: bool = False) -> dict:
        """Discover available index tables using INDEX_METADATA from idc-index-data.

        This method uses the INDEX_METADATA variable from the idc-index-data package
        to discover all available indices and their schemas without requiring network calls.

        Args:
            refresh: Kept for API compatibility, but ignored (no-op).

        Returns:
            dict: A dictionary of available indices with their descriptions, URLs,
                installation status, file paths, and schemas.
        """
        # Return cached data if available and refresh is not requested
        if hasattr(self, "indices_overview") and not refresh:
            return self.indices_overview

        indices_overview = {}

        # Map internal names to canonical names
        bundled_indices_map = {
            "idc_index": "index",
            "prior_versions_index": "prior_versions_index",
        }

        # Bucket location of the non-bundled indices for this idc-index-data version
        asset_endpoint_url = (
            f"{INDEX_BUCKET_URL}/{idc_index_data.__version__}/release_artifacts"
        )

        for internal_name, metadata in INDEX_METADATA.items():
            # Determine canonical name
            canonical_name = bundled_indices_map.get(internal_name, internal_name)

            # Extract description from schema
            description = metadata["schema"].get(
                "table_description", f"Index: {canonical_name}"
            )

            # Check if parquet file is bundled or needs download
            parquet_filepath = metadata.get("parquet_filepath")
            if parquet_filepath is not None:
                # Index is bundled with the package
                indices_overview[canonical_name] = {
                    "description": description,
                    "installed": True,
                    "url": None,
                    "file_path": str(parquet_filepath),
                    "schema": metadata["schema"],
                }
            else:
                # Index is not bundled, needs to be downloaded
                download_url = f"{asset_endpoint_url}/{canonical_name}.parquet"
                local_path = os.path.join(
                    self.indices_data_dir, f"{canonical_name}.parquet"
                )
                # Check if already downloaded
                installed = os.path.exists(local_path)

                indices_overview[canonical_name] = {
                    "description": description,
                    "installed": installed,
                    "url": download_url,
                    "file_path": local_path if installed else None,
                    "schema": metadata["schema"],
                }

        return indices_overview

    def refresh_indices_overview(self) -> dict:
        """Refresh the list of available indices from INDEX_METADATA.

        This method re-populates the indices_overview dictionary from INDEX_METADATA.
        Kept for API compatibility, but no longer performs network calls.

        Returns:
            dict: The refreshed indices_overview dictionary.
        """
        self.indices_overview = self._discover_available_indices(refresh=True)
        return self.indices_overview

    def get_index_schema(self, index_name: str) -> dict | None:
        """Get the full schema for an index, including column definitions.

        This method returns the JSON schema for the specified index. The schema
        includes table_description and column definitions with name, type, mode,
        and description. Schemas are loaded from INDEX_METADATA during discovery.

        Args:
            index_name: The name of the index to get the schema for.

        Returns:
            dict or None: The schema dictionary containing 'table_description' and
                'columns', or None if the schema is not available.
        """
        if index_name not in self.indices_overview:
            logger.error(f"Index {index_name} is not available.")
            return None

        # Return schema from indices_overview
        return self.indices_overview[index_name].get("schema")

    @staticmethod
    def _replace_aws_with_gcp_buckets(dataframe, column_name):
        # mapping from AWS to GCS buckets is fixed
        replacements = {
            r"s3://idc-open-data-two/": r"s3://idc-open-idc1/",
            r"s3://idc-open-data-cr/": r"s3://idc-open-cr/",
            # as of IDC v20, we use a new bucket that has the same name as AWS
            # for `idc-open-data` - no need to replace
            # r"s3://idc-open-data/": r"s3://public-datasets-idc/",
        }

        # Function to apply replacements
        def replace_url_parts(url):
            for old, new in replacements.items():
                url = re.sub(old, new, url)
            return url

        # Apply the replacements to the requested column
        dataframe[column_name] = dataframe[column_name].apply(replace_url_parts)

    @staticmethod
    def _filter_dataframe_by_id(key, dataframe, _id):
        values = _id
        if isinstance(_id, str):
            values = [_id]
        filtered_df = dataframe[dataframe[key].isin(values)].copy()
        if filtered_df.empty:
            error_message = f"No data found for the {key} with the values {values}."
            raise ValueError(error_message)
        return filtered_df

    @staticmethod
    def _safe_filter_by_selection(
        df_index,
        collection_id,
        patientId,
        studyInstanceUID,
        seriesInstanceUID,
        sopInstanceUID,
        crdc_series_uuid,
    ):
        if collection_id is not None:
            if not isinstance(collection_id, str) and not isinstance(
                collection_id, list
            ):
                raise TypeError("collection_id must be a string or list of strings")
        if patientId is not None:
            if not isinstance(patientId, str) and not isinstance(patientId, list):
                raise TypeError("patientId must be a string or list of strings")
        if studyInstanceUID is not None:
            if not isinstance(studyInstanceUID, str) and not isinstance(
                studyInstanceUID, list
            ):
                raise TypeError("studyInstanceUID must be a string or list of strings")
        if seriesInstanceUID is not None:
            if not isinstance(seriesInstanceUID, str) and not isinstance(
                seriesInstanceUID, list
            ):
                raise TypeError("seriesInstanceUID must be a string or list of strings")
        if sopInstanceUID is not None:
            if not isinstance(sopInstanceUID, str) and not isinstance(
                sopInstanceUID, list
            ):
                raise TypeError("sopInstanceUID must be a string or list of strings")

        if crdc_series_uuid is not None:
            if not isinstance(crdc_series_uuid, str) and not isinstance(
                crdc_series_uuid, list
            ):
                raise TypeError("crdc_series_uuid must be a string or list of strings")

        # Here we go down-up the hierarchy of filtering, taking into
        # account the direction of one-to-many relationships
        #   one crdc_series_uuid can be associated with one and only one SeriesInstanceUID
        #   one SeriesInstanceUID can be associated with one and only one StudyInstanceUID
        #   one StudyInstanceUID can be associated with one and only one PatientID
        #   one PatientID can be associated with one and only one collection_id
        # because of this we do not need to apply attributes above the given defined
        # attribute in the hierarchy
        # The earlier implemented behavior was a relic of the API from a different system
        # that influenced the API of SlicerIDCIndex, and propagated into idc-index. Unfortunately.

        if crdc_series_uuid is not None:
            result_df = IDCClient._filter_dataframe_by_id(
                "crdc_series_uuid", df_index, crdc_series_uuid
            )
            return result_df

        if sopInstanceUID is not None:
            result_df = IDCClient._filter_by_dicom_instance_uid(
                df_index, sopInstanceUID
            )
            return result_df

        if seriesInstanceUID is not None:
            result_df = IDCClient._filter_by_dicom_series_uid(
                df_index, seriesInstanceUID
            )
            return result_df

        if studyInstanceUID is not None:
            result_df = IDCClient._filter_by_dicom_study_uid(df_index, studyInstanceUID)
            return result_df

        if patientId is not None:
            result_df = IDCClient._filter_by_patient_id(df_index, patientId)
            return result_df

        if collection_id is not None:
            result_df = IDCClient._filter_by_collection_id(df_index, collection_id)
            return result_df

        return None

    def _filter_by_analysis_results(self, df, analysis_result_id, analysis_results):
        """Filter the selection by analysis results membership.

        The membership of the series in the analysis results is established using the
        main index, matching on SeriesInstanceUID, since not all of the indices
        used for the download include the analysis_result_id column.
        """
        if analysis_result_id is not None:
            if not isinstance(analysis_result_id, str) and not isinstance(
                analysis_result_id, list
            ):
                raise TypeError(
                    "analysis_result_id must be a string or list of strings"
                )
            if analysis_results == "exclude":
                raise ValueError(
                    "analysis_result_id cannot be used when analysis_results is 'exclude'"
                )
            analysis_series = IDCClient._filter_dataframe_by_id(
                "analysis_result_id", self.index, analysis_result_id
            )["SeriesInstanceUID"]
            df = df[df["SeriesInstanceUID"].isin(analysis_series)]
            if df.empty:
                error_message = f"No series from analysis_result_id {analysis_result_id} found in the selection."
                raise ValueError(error_message)

        if analysis_results in ("exclude", "only"):
            analysis_series = self.index.loc[
                self.index["analysis_result_id"].notna(), "SeriesInstanceUID"
            ]
            is_analysis_series = df["SeriesInstanceUID"].isin(analysis_series)
            if analysis_results == "exclude":
                df = df[~is_analysis_series]
                if df.empty:
                    raise ValueError(
                        "All series in the selection belong to analysis results, nothing left to download with analysis_results='exclude'."
                    )
            else:
                df = df[is_analysis_series]
                if df.empty:
                    raise ValueError(
                        "None of the series in the selection belong to analysis results, nothing left to download with analysis_results='only'."
                    )

        return df

    @staticmethod
    def _filter_by_collection_id(df_index, collection_id):
        return IDCClient._filter_dataframe_by_id(
            "collection_id", df_index, collection_id
        )

    @staticmethod
    def _filter_by_patient_id(df_index, patient_id):
        return IDCClient._filter_dataframe_by_id("PatientID", df_index, patient_id)

    @staticmethod
    def _filter_by_dicom_study_uid(df_index, dicom_study_uid):
        return IDCClient._filter_dataframe_by_id(
            "StudyInstanceUID", df_index, dicom_study_uid
        )

    @staticmethod
    def _filter_by_dicom_series_uid(df_index, dicom_series_uid):
        return IDCClient._filter_dataframe_by_id(
            "SeriesInstanceUID", df_index, dicom_series_uid
        )

    @staticmethod
    def _filter_by_dicom_instance_uid(df_index, dicom_instance_uid):
        return IDCClient._filter_dataframe_by_id(
            "SOPInstanceUID", df_index, dicom_instance_uid
        )

    @staticmethod
    def get_idc_version():
        """Returns the version of IDC data used in idc-index."""
        idc_version = Version(idc_index_data.__version__).major
        return f"v{idc_version}"

    @staticmethod
    def _check_create_directory(download_dir):
        """Mimic behavior of s5cmd and create the download directory if it does not exist."""
        download_dir = Path(download_dir)
        download_dir.mkdir(parents=True, exist_ok=True)

        return str(download_dir.resolve())

    @staticmethod
    def _sql_string_literal(value):
        """Return value as a single-quoted SQL string literal, escaping any single quotes.

        This must only be applied where a value is embedded in an SQL query; the
        unescaped value should be used everywhere else (e.g., file system paths).
        """
        return "'" + str(value).replace("'", "''") + "'"

    @staticmethod
    def _s5cmd_quoted_path(path):
        """Return path as a double-quoted argument for an s5cmd manifest command.

        s5cmd parses manifest lines following shell quoting rules, so backslashes
        and double quotes in the path need to be escaped.
        """
        return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'

    def _validate_disk_space(self, download_dir, disk_size_needed):
        """Check if there is sufficient disk space for the download.

        Args:
            download_dir: The directory where files will be downloaded.
            disk_size_needed: The size needed in MB.

        Raises:
            IDCClientInsufficientDiskSpaceError: If there is not enough disk space.
        """
        disk_free_space_MB = psutil.disk_usage(download_dir).free / (1000 * 1000)
        disk_size_needed_str = self._format_size(disk_size_needed)
        disk_free_space_str = self._format_size(disk_free_space_MB)
        logger.info("Disk size needed: " + disk_size_needed_str)
        logger.info("Disk size available: " + disk_free_space_str)
        if disk_free_space_MB < disk_size_needed:
            logger.error("Not enough free space on disk to download the files.")
            raise IDCClientInsufficientDiskSpaceError(
                disk_space_needed=disk_size_needed_str,
                disk_space_available=disk_free_space_str,
            )

    def fetch_index(self, index_name) -> None:
        """Downloads requested index and adds this index joined with the main index as respective class attribute.

        Args:
            index (str): Name of the index to be downloaded.
        """
        if index_name not in self.indices_overview:
            logger.error(f"Index {index_name} is not available and can not be fetched.")
            return
        if self.indices_overview[index_name]["installed"]:
            # Index is already installed, load it from disk if not already loaded
            if not hasattr(self, index_name) or getattr(self, index_name) is None:
                filepath = self.indices_overview[index_name]["file_path"]
                if filepath and os.path.exists(filepath):
                    logger.info(
                        f"Index {index_name} already installed, loading from {filepath}"
                    )
                    index_table = pd.read_parquet(filepath)
                    setattr(self, index_name, index_table)
                else:
                    logger.warning(
                        f"Index {index_name} marked as installed but file not found. Re-downloading."
                    )
                    # Reset installed status to allow download
                    self.indices_overview[index_name]["installed"] = False
                    self.indices_overview[index_name]["file_path"] = None
                    # Fall through to the download logic below instead of recursive call
            else:
                logger.warning(
                    f"Index {index_name} already installed and will not be fetched again."
                )
                return

        # Download the index if not installed
        if not self.indices_overview[index_name]["installed"]:
            logger.info("Fetching index %s", index_name)
            url = self.indices_overview[index_name]["url"]
            filepath = os.path.join(
                self.indices_data_dir,
                f"{index_name}.parquet",
            )
            try:
                _download_verified(url, filepath)
            except requests.HTTPError as e:
                logger.error(
                    f"Failed to fetch index from URL {url}: {e.response.status_code}"
                )
            else:
                index_table = pd.read_parquet(filepath)
                # index_table = index_table.merge(
                #    self.index[["series_aws_url", "SeriesInstanceUID"]],
                #    on="SeriesInstanceUID", how="left"
                # )
                # TODO: consider switching to class variable!
                # setattr(self.__class__, index_name, index_table)
                setattr(self, index_name, index_table)
                self.indices_overview[index_name]["installed"] = True
                self.indices_overview[index_name]["file_path"] = filepath
        # if clinical_index is requested, likely the user will need clinical data
        # download it here, given that the size is small (about 8 MB as of IDC v25)
        if index_name == "clinical_index":
            self._install_clinical_data()

    @staticmethod
    def _missing_clinical_tables(clinical_index, clinical_data_dir) -> list[str]:
        """Return the tables listed in clinical_index that have no Parquet file on disk."""
        return [
            table_name
            for table_name in clinical_index["short_table_name"].unique()
            if not any(Path(clinical_data_dir, table_name).glob("*.parquet"))
        ]

    def _install_clinical_data(self) -> None:
        """Make the clinical tables for this IDC version available in clinical_data_dir.

        The tables are downloaded only if one listed in clinical_index is missing
        on disk, so once downloaded they can be used without network access.
        """
        clinical_data_dir = os.path.join(self.idc_data_dir, "clinical_data")
        if self.clinical_index is not None and not self._missing_clinical_tables(
            self.clinical_index, clinical_data_dir
        ):
            logger.info("Using IDC clinical data from %s", clinical_data_dir)
            self.clinical_data_dir = clinical_data_dir
            return

        logger.info(
            "Since clinical_index was fetched, also installing corresponding tables."
        )
        self.clinical_data_dir = clinical_data_dir
        idc_clinical_data_release_url = (
            f"s3://idc-open-metadata/bigquery_export/idc_{self.idc_version}_clinical/*"
        )
        result = subprocess.run(
            [
                self.s5cmdPath,
                "--no-sign-request",
                "cp",
                idc_clinical_data_release_url,
                self.clinical_data_dir,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        if result.stderr and result.stdout.startswith("ERROR"):
            logger.error("Failed to download IDC clinical data.")
        else:
            logger.info(
                "IDC clinical data downloaded successfully to %s",
                self.clinical_data_dir,
            )

    def get_clinical_table(self, table_name):
        """Returns the requested clinical table as a pandas DataFrame.

        Fetches clinical_index and the clinical tables first if they are not yet
        available, downloading only what is missing on disk.

        Args:
            table_name (str): Name of the clinical table to be loaded.

        Returns:
            pandas.DataFrame: The requested clinical table.
        """
        if self.clinical_data_dir is None:
            if self.clinical_index is None:
                self.fetch_index("clinical_index")
            else:
                self._install_clinical_data()
        if self.clinical_data_dir is None:
            logger.error(
                "Clinical data directory is not available. Please fetch clinical_index first."
            )
            return None

        table_path = os.path.join(self.clinical_data_dir, table_name)
        if not os.path.exists(table_path):
            logger.error(f"Table {table_name} is not found in {table_path}.")
            return None

        return pd.read_parquet(table_path)

    def get_collections(self):
        """Returns the collections present in IDC."""
        unique_collections = self.index["collection_id"].unique()
        return unique_collections.tolist()

    def get_series_size(self, seriesInstanceUID):
        """Gets cumulative size (MB) of the DICOM instances in a given SeriesInstanceUID.

        Args:
            seriesInstanceUID (str): The DICOM SeriesInstanceUID.

        Returns:
            float: The cumulative size of the DICOM instances in the given SeriesInstanceUID rounded to two digits, in MB.

        Raises:
            ValueError: If the `seriesInstanceUID` does not exist.
        """

        resp = self._filter_dataframe_by_id(
            "SeriesInstanceUID", self.index, seriesInstanceUID
        )["series_size_MB"].iloc[0]
        return resp

    def get_patients(self, collection_id, outputFormat="dict"):
        """Gets the patients in a collection.

        Args:
            collection_id (str or list[str]): The collection id or list of collection ids. This should be in lower case separated by underscores.
                For example, 'pdmr_texture_analysis'. or ['pdmr_texture_analysis','nlst']

            outputFormat (str): The format in which to return the patient IDs. Available options are 'dict',
                'df', and 'list'. Default is 'dict'.

        Returns:
            dict or pandas.DataFrame or list: Patient IDs in the requested output format. By default, it returns a dictionary.

        Raises:
            ValueError: If `outputFormat` is not one of 'dict', 'df', 'list'.
        """
        if not isinstance(collection_id, str) and not isinstance(collection_id, list):
            raise TypeError("collection_id must be a string or list of strings")

        if outputFormat not in ["dict", "df", "list"]:
            raise ValueError("outputFormat must be either 'dict', 'df', or 'list")

        patient_df = self._filter_by_collection_id(self.index, collection_id)

        if outputFormat == "list":
            response = patient_df["PatientID"].unique().tolist()
        else:
            sql = """
                SELECT
                    PatientID,
                    STRING_AGG(DISTINCT PatientSex) as PatientSex,
                    STRING_AGG(DISTINCT PatientAge) as PatientAge
                FROM
                    patient_df
                GROUP BY
                    PatientID
                ORDER BY
                    PatientID
                """
            patient_df = duckdb.sql(sql).df()
            # Convert DataFrame to a list of dictionaries for the API-like response
            if outputFormat == "dict":
                response = patient_df.to_dict(orient="records")
            else:
                response = patient_df

        logger.debug("Get patient response: %s", str(response))

        return response

    def get_dicom_studies(self, patientId, outputFormat="dict"):
        """Returns Studies for a given patient or list of patients.

        Args:
            patientId (str or list of str): The patient Id or a list of patient Ids.

            outputFormat (str): The format in which to return the studies. Available options are 'dict',
                'df', and 'list'. Default is 'dict'.

        Returns:
            dict or pandas.DataFrame or list: Studies in the requested output format. By default, it returns a dictionary.

        Raises:
            ValueError: If `outputFormat` is not one of 'dict', 'df', 'list'.
            ValueError: If any of the `patientId` does not exist.
        """
        if not isinstance(patientId, str) and not isinstance(patientId, list):
            raise TypeError("patientId must be a string or list of strings")

        if outputFormat not in ["dict", "df", "list"]:
            raise ValueError("outputFormat must be either 'dict' or 'df' or 'list'")

        studies_df = self._filter_by_patient_id(self.index, patientId)

        if outputFormat == "list":
            response = studies_df["StudyInstanceUID"].unique().tolist()
        else:
            sql = """
                SELECT
                    StudyInstanceUID,
                    STRING_AGG(DISTINCT StudyDate) as StudyDate,
                    STRING_AGG(DISTINCT StudyDescription) as StudyDescription,
                    COUNT(SeriesInstanceUID) as SeriesCount
                FROM
                    studies_df
                GROUP BY
                    StudyInstanceUID
                ORDER BY
                    2,3,4
                """
            studies_df = duckdb.query(sql).df()

            if outputFormat == "dict":
                response = studies_df.to_dict(orient="records")
            else:
                response = studies_df

        logger.debug("Get patient study response: %s", str(response))

        return response

    def get_dicom_series(self, studyInstanceUID, outputFormat="dict"):
        """Returns Series for a given study or list of studies.

        Args:
            studyInstanceUID (str or list of str): The DICOM StudyInstanceUID or a list of StudyInstanceUIDs.

            outputFormat (str): The format in which to return the series. Available options are 'dict',
                'df', and 'list'. Default is 'dict'.

        Returns:
            dict or pandas.DataFrame or list: Series in the requested output format. By default, it returns a dictionary.

        Raises:
            ValueError: If `outputFormat` is not one of 'dict', 'df', 'list'.
            ValueError: If any of the `studyInstanceUID` does not exist.
        """
        if not isinstance(studyInstanceUID, str) and not isinstance(
            studyInstanceUID, list
        ):
            raise TypeError("studyInstanceUID must be a string or list of strings")

        if outputFormat not in ["dict", "df", "list"]:
            raise ValueError("outputFormat must be either 'dict' or 'df' or 'list'")

        series_df = self._filter_by_dicom_study_uid(self.index, studyInstanceUID)

        if outputFormat == "list":
            response = series_df["SeriesInstanceUID"].unique().tolist()
        else:
            series_df = series_df.rename(
                columns={
                    "collection_id": "Collection",
                    "instanceCount": "instance_count",
                }
            )
            series_df["ImageCount"] = 1
            series_df = series_df[
                [
                    "StudyInstanceUID",
                    "SeriesInstanceUID",
                    "Modality",
                    "SeriesDate",
                    "Collection",
                    "BodyPartExamined",
                    "SeriesDescription",
                    "Manufacturer",
                    "ManufacturerModelName",
                    "series_size_MB",
                    "SeriesNumber",
                    "instance_count",
                    "ImageCount",
                ]
            ]

            series_df = series_df.drop_duplicates().sort_values(
                by=[
                    "Modality",
                    "SeriesDate",
                    "SeriesDescription",
                    "BodyPartExamined",
                    "SeriesNumber",
                ]
            )
            # Convert DataFrame to a list of dictionaries for the API-like response
            if outputFormat == "dict":
                response = series_df.to_dict(orient="records")
            else:
                response = series_df
        logger.debug("Get series response: %s", str(response))

        return response

    def get_series_file_URLs(self, seriesInstanceUID, source_bucket_location="aws"):
        """Get the URLs of the files corresponding to the DICOM instances in a given SeriesInstanceUID.

        Args:
            seriesInstanceUID: string containing the value of DICOM SeriesInstanceUID to filter by
            source_bucket_location: string containing the source bucket location, either "aws" or "gcs"

        Returns:
            list of strings containing the AWS S3 URLs of the files corresponding to the SeriesInstanceUID
        """
        if seriesInstanceUID not in self.index["SeriesInstanceUID"].values:
            raise ValueError("SeriesInstanceUID not found in IDC index.")

        selected_series_df = self.index[
            self.index["SeriesInstanceUID"] == seriesInstanceUID
        ].copy()
        selected_series_df["series_aws_url"] = (
            "s3://"
            + selected_series_df["aws_bucket"]
            + "/"
            + selected_series_df["crdc_series_uuid"]
            + "/"
        )

        endpoint = aws_endpoint_url
        if source_bucket_location == "gcs":
            self._replace_aws_with_gcp_buckets(selected_series_df, "series_aws_url")
            endpoint = gcp_endpoint_url
        elif source_bucket_location != "aws":
            raise ValueError(
                "Argument 'source_bucket_location' must be either 'gcs' or 'aws'."
            )

        s3_url = selected_series_df["series_aws_url"].values[0]

        # Run the s5cmd ls command and capture its output
        result = subprocess.run(
            [
                self.s5cmdPath,
                "--endpoint-url",
                endpoint,
                "--no-sign-request",
                "ls",
                s3_url,
            ],
            stdout=subprocess.PIPE,
            check=False,
        )
        output = result.stdout.decode("utf-8")

        # Parse the output to get the file names
        lines = output.split("\n")
        file_names = [
            s3_url + line.split()[-1]
            for line in lines
            if line and line.split()[-1].endswith(".dcm")
        ]

        return file_names

    def get_instance_file_URL(self, sopInstanceUID, source_bucket_location="aws"):
        """Get the bucket URL of the file corresponding to a given SOPInstanceUID.

        This function will only return the URL for the Slide Microscopy (SM) instances,
        which are maintained in the `sm_instance_index` table.

        Args:
            sopInstanceUID: string containing the value of DICOM SOPInstanceUID
            source_bucket_location: string containing the source bucket location, either "aws" or "gcs"

        Returns:
            string containing the bucket URL of the file corresponding to the SOPInstanceUID,
            or None if the SOPInstanceUID is not recognized
        """
        # sm_instance_index is required to complete this operation - install it!
        self.fetch_index("sm_instance_index")

        if self.sm_instance_index is None:
            logger.error(
                "sm_instance_index could not be installed. Please install it first using fetch_index."
            )
            return None

        if sopInstanceUID not in self.sm_instance_index["SOPInstanceUID"].values:  # pylint: disable=unsubscriptable-object
            raise ValueError("SOPInstanceUID not found in IDC sm_instance_index.")

        # merge with the main index to get series_aws_url
        selected_instance_df = self.sm_instance_index[  # pylint: disable=unsubscriptable-object
            self.sm_instance_index["SOPInstanceUID"] == sopInstanceUID  # pylint: disable=unsubscriptable-object
        ].copy()[["SeriesInstanceUID", "SOPInstanceUID", "crdc_instance_uuid"]]
        selected_instance_df = pd.merge(
            selected_instance_df,
            self.index,
            on="SeriesInstanceUID",
            how="left",
        )

        if source_bucket_location == "gcs":
            # replace AWS with the GCP bucket
            self._replace_aws_with_gcp_buckets(selected_instance_df, "series_aws_url")
        elif source_bucket_location != "aws":
            raise ValueError(
                "Argument 'source_bucket_location' must be either 'gcs' or 'aws'."
            )

        # instance files are named using crdc_instance_uuid
        series_url = selected_instance_df.iloc[0]["series_aws_url"][:-1]
        instance_uuid = selected_instance_df.iloc[0]["crdc_instance_uuid"]
        return series_url + instance_uuid + ".dcm"

    def get_viewer_URL(
        self, seriesInstanceUID=None, studyInstanceUID=None, viewer_selector=None
    ):
        """Get the URL of the IDC viewer for the given series or study in IDC based on
        the provided SeriesInstanceUID or StudyInstanceUID. If StudyInstanceUID is not provided,
        it will be automatically deduced. If viewer_selector is not provided, default viewers
        will be used (OHIF v3 for radiology modalities, and Slim for SM).

        This function will validate the provided SeriesInstanceUID or StudyInstanceUID against IDC
        index to ensure that the series or study is available in IDC.

        Args:
            SeriesInstanceUID: string containing the value of DICOM SeriesInstanceUID for a series
                available in IDC

            StudyInstanceUID: string containing the value of DICOM SeriesInstanceUID for a series
                available in IDC

            viewer_selector: string containing the name of the viewer to use. Must be one of the following:
                ohif_v2, ohif_v3, or slim. If not provided, default viewers will be used: slim for studies that contain SM modality and ohif_v3 for radiology.

        Returns:
            string containing the IDC viewer URL for the requested selection
        """
        if seriesInstanceUID is None and studyInstanceUID is None:
            raise ValueError(
                "Either SeriesInstanceUID or StudyInstanceUID, or both, must be provided."
            )

        if (
            seriesInstanceUID is not None
            and seriesInstanceUID not in self.index["SeriesInstanceUID"].values
        ):
            raise ValueError("SeriesInstanceUID not found in IDC index.")

        if (
            studyInstanceUID is not None
            and studyInstanceUID not in self.index["StudyInstanceUID"].values
        ):
            raise ValueError("StudyInstanceUID not found in IDC index.")

        if viewer_selector is not None and viewer_selector not in [
            "ohif_v2",
            "ohif_v3",
            "slim",
        ]:
            raise ValueError(
                "viewer_selector must be one of 'ohif_v2', 'ohif_v3',  or 'slim'."
            )

        modality = None

        if studyInstanceUID is None:
            # Get StudyInstanceUID and all modalities in the study using a single query
            query = f"""
            WITH study_info AS (
                SELECT DISTINCT StudyInstanceUID
                FROM index
                WHERE SeriesInstanceUID='{seriesInstanceUID}'
            )
            SELECT
                DISTINCT(s.StudyInstanceUID),
                index.Modality
            FROM
                index
            JOIN
                study_info s ON index.StudyInstanceUID = s.StudyInstanceUID
            """
            query_result = self.sql_query(query)
            studyInstanceUID = query_result.StudyInstanceUID[0]
        else:
            # Query all modalities for the provided study
            query = f"""
            SELECT
                DISTINCT(Modality) AS Modality
            FROM
                index
            WHERE
                StudyInstanceUID='{studyInstanceUID}'
            """
            query_result = self.sql_query(query)

        modality = query_result.Modality.values

        viewer_url = None
        if viewer_selector is None:
            if "SM" in modality:
                viewer_selector = "slim"
            else:
                viewer_selector = "ohif_v3"

        if viewer_selector == "ohif_v2":
            if seriesInstanceUID is None:
                viewer_url = f"https://viewer.imaging.datacommons.cancer.gov/viewer/{studyInstanceUID}"
            else:
                viewer_url = f"https://viewer.imaging.datacommons.cancer.gov/viewer/{studyInstanceUID}?SeriesInstanceUID={seriesInstanceUID}"
        elif viewer_selector == "ohif_v3":
            if seriesInstanceUID is None:
                viewer_url = f"https://viewer.imaging.datacommons.cancer.gov/v3/viewer/?StudyInstanceUIDs={studyInstanceUID}"
            else:
                viewer_url = f"https://viewer.imaging.datacommons.cancer.gov/v3/viewer/?StudyInstanceUIDs={studyInstanceUID}&initialSeriesInstanceUID={seriesInstanceUID}"
        elif viewer_selector == "volview":
            # TODO! Not implemented yet
            viewer_url = None
        elif viewer_selector == "slim":
            if seriesInstanceUID is None:
                viewer_url = f"https://viewer.imaging.datacommons.cancer.gov/slim/studies/{studyInstanceUID}"
            else:
                viewer_url = f"https://viewer.imaging.datacommons.cancer.gov/slim/studies/{studyInstanceUID}/series/{seriesInstanceUID}"

        return viewer_url

    def _validate_update_manifest_and_get_download_size(
        self,
        manifestFile,
        downloadDir,
        validate_manifest,
        use_s5cmd_sync,
        dirTemplate,
    ) -> tuple[float, str, Path]:
        """Validates the manifest file by checking the URLs in the manifest.

        Args:
            manifestFile (str): The path to the manifest file.
            downloadDir (str): The path to the download directory.
            validate_manifest (bool): If True, validates the manifest for any errors. Defaults to True.
            show_progress_bar (bool): If True, tracks the progress of download
            use_s5cmd_sync (bool): If True, will use s5cmd sync operation instead of cp when downloadDirectory is not empty; this can significantly improve the download speed if the content is partially downloaded
            dirTemplate (str): A template string for the directory path. Must start with %. Defaults to index.DOWNLOAD_HIERARCHY_DEFAULT. It can contain attributes (PatientID, collection_id, Modality, StudyInstanceUID, SeriesInstanceUID) wrapped in '%'. Special characters can be used as connectors: '-' (hyphen), '/' (slash for subdirectories), '_' (underscore). Can be disabled by None.

        Returns:
            total_size (float): The total size of all series in the manifest file.
            endpoint_to_use (str): The endpoint URL to use (either AWS or GCP).
            temp_manifest_file(Path): Path to the temporary manifest file for downstream steps
        Raises:
            ValueError: If the manifest file does not exist, if any URL in the manifest file is invalid, or if any URL is inaccessible in both AWS and GCP.
            Exception: If the manifest contains URLs from both AWS and GCP.
        """
        logger.debug("manifest validation is requested: " + str(validate_manifest))

        logger.debug("Parsing the manifest. Please wait..")
        # Read the manifest as a csv file
        manifest_df = pd.read_csv(
            manifestFile, comment="#", skip_blank_lines=True, header=None
        )

        # Rename the column
        manifest_df.columns = ["manifest_cp_cmd"]

        # remove all rows that do not contain an S3 URL
        manifest_df = manifest_df[
            manifest_df["manifest_cp_cmd"].str.contains(r"s3://", na=False)
        ]

        # create a copy of the index
        index_df_copy = self.index[
            [
                "SeriesInstanceUID",
                "aws_bucket",
                "crdc_series_uuid",
                "series_size_MB",
                "PatientID",
                "collection_id",
                "Modality",
                "StudyInstanceUID",
            ]
        ]
        prior_versions_index_df_copy = self.prior_versions_index[
            [
                "SeriesInstanceUID",
                "aws_bucket",
                "crdc_series_uuid",
                "series_size_MB",
                "PatientID",
                "collection_id",
                "Modality",
                "StudyInstanceUID",
            ]
        ]

        # use default hierarchy
        if dirTemplate is not None:
            hierarchy = self._generate_sql_concat_for_building_directory(
                dirTemplate=dirTemplate, downloadDir=downloadDir
            )
        else:
            hierarchy = f"CONCAT({self._sql_string_literal(downloadDir)})"

        # Extract s3 url and crdc_series_uuid from the manifest copy commands
        # Next, construct aws_series_url in the index and
        # try to verify if every series in the manifest is present in the index

        sql = f"""
            PRAGMA disable_progress_bar;
            WITH
            index_temp AS (
            SELECT
                seriesInstanceUID,
                CONCAT('s3://',aws_bucket,'/',crdc_series_uuid,'/*') AS series_aws_url,
                series_size_MB,
                {hierarchy} AS path,
                crdc_series_uuid AS index_crdc_series_uuid
            FROM
                index_df_copy),
            manifest_temp AS (
            SELECT
                manifest_cp_cmd,
                REGEXP_EXTRACT(manifest_cp_cmd, '(?:.*?\\/){{3}}([^\\/?#]+)', 1) AS manifest_crdc_series_uuid,
                REGEXP_EXTRACT(manifest_cp_cmd, 's3://\\S+') AS s3_url,
            FROM
                manifest_df
            WHERE
                REGEXP_EXTRACT(manifest_cp_cmd, 's3://\\S+') IS NOT NULL)
            SELECT
                seriesInstanceuid,
                index_crdc_series_uuid,
                s3_url,
                path,
                series_size_MB,
                index_crdc_series_uuid is not NULL as crdc_series_uuid_match,
                s3_url==series_aws_url AS s3_url_match,
                manifest_temp.manifest_cp_cmd,
            CASE
                WHEN s3_url==series_aws_url THEN 'aws'
            ELSE
                'unknown'
            END
                AS endpoint
            FROM
                manifest_temp
            LEFT JOIN
                index_temp
            ON
                index_temp.index_crdc_series_uuid = manifest_temp.manifest_crdc_series_uuid
        """
        merged_df = duckdb.query(sql).df()

        endpoint_to_use = None

        if not all(merged_df["crdc_series_uuid_match"]):
            missing_manifest_cp_cmds = merged_df.loc[
                ~merged_df["crdc_series_uuid_match"], "manifest_cp_cmd"
            ]
            missing_in_main_cnt = len(missing_manifest_cp_cmds.tolist())
            logger.warning(
                f"The total of {missing_in_main_cnt} copy commands are not recognized as referencing any associated series in the main index.\n"
                "This means either these commands are invalid, or they may correspond to files available in a release of IDC\n"
                f"different from {self.get_idc_version()} used in this version of idc-index. Prior data releases will be checked next."
            )

            logger.debug(
                "Checking if the requested data is available in other idc versions "
            )

            missing_series_sql = f"""
            PRAGMA disable_progress_bar;
            WITH
            index_temp AS
            (SELECT
                seriesInstanceUID,
                CONCAT('s3://',aws_bucket,'/',crdc_series_uuid,'/*') AS series_aws_url,
                series_size_MB,
                {hierarchy} AS path,
                crdc_series_uuid AS index_crdc_series_uuid
            FROM
                index_df_copy
            union by name
            SELECT
                seriesInstanceUID,
                CONCAT('s3://',aws_bucket,'/',crdc_series_uuid,'/*') AS series_aws_url,
                series_size_MB,
                 {hierarchy} AS path,
                 crdc_series_uuid AS index_crdc_series_uuid
            FROM
                prior_versions_index_df_copy pvip

            ),
            manifest_temp AS (
            SELECT
                manifest_cp_cmd,
                REGEXP_EXTRACT(manifest_cp_cmd, '(?:.*?\\/){{3}}([^\\/?#]+)', 1) AS manifest_crdc_series_uuid,
                REGEXP_REPLACE(regexp_replace(manifest_cp_cmd, 'cp ', ''), '\\s[^\\s]*$', '') AS s3_url,
            FROM
                manifest_df
            WHERE
                REGEXP_REPLACE(regexp_replace(manifest_cp_cmd, 'cp ', ''), '\\s[^\\s]*$', '') IS NOT NULL)
            SELECT
                seriesInstanceuid,
                index_crdc_series_uuid,
                s3_url,
                path,
                series_size_MB,
                index_crdc_series_uuid is not NULL as crdc_series_uuid_match,
                TRIM(s3_url) = TRIM(series_aws_url) AS s3_url_match,
                manifest_temp.manifest_cp_cmd,
            CASE
                WHEN TRIM(s3_url) = TRIM(series_aws_url) THEN 'aws'
            ELSE
                'unknown'
            END
                AS endpoint
            FROM
                manifest_temp
            LEFT JOIN
                index_temp
            ON
                index_temp.index_crdc_series_uuid = manifest_temp.manifest_crdc_series_uuid
            """
            merged_df = duckdb.sql(missing_series_sql).df()
            if not all(merged_df["crdc_series_uuid_match"]):
                missing_manifest_cp_cmds = merged_df.loc[
                    ~merged_df["crdc_series_uuid_match"], "manifest_cp_cmd"
                ]
                logger.error(
                    "The following manifest copy commands are not recognized as referencing any associated series in any release of IDC.\n"
                    "These commands may be invalid. Please submit an issue on https://github.com/ImagingDataCommons/idc-index/issues \n"
                    "The corresponding files could not be downloaded.\n"
                )
                logger.error("\n" + "\n".join(missing_manifest_cp_cmds.tolist()))
            else:
                logger.info("All of the identifiers from manifest have been resolved!")

        # `idc-open-data` bucket is present in both AWS and GCP, this is why we skip checking endpoint
        # for the URLs that contain `idc-open-data`
        provider_specific_urls = merged_df[
            ~merged_df["s3_url"].str.contains("/idc-open-data/")
        ]

        if validate_manifest:
            # Check if there is more than one endpoint
            if len(provider_specific_urls["endpoint"].unique()) > 1:
                logger.error("A mix of endpoint s3_urls encountered!")
                for endpoint in merged_df["endpoint"].unique():
                    sample_s3_url = merged_df[
                        merged_df["endpoint"] == endpoint
                    ].s3_url.values[0]
                    logger.error(f"  Endpoint {endpoint} s3_url {sample_s3_url}")
                raise ValueError(
                    "Either GCS bucket path is invalid or manifest has a mix of GCS and AWS urls. "
                )
            elif provider_specific_urls.empty:
                # if all URLs are from idc-open-data, default to AWS
                endpoint_to_use = aws_endpoint_url
            else:  # provider_specific_urls["endpoint"].unique()) == 1
                if provider_specific_urls["endpoint"].values[0] == "aws":
                    logger.debug("Detected AWS as the endpoint to use")
                    endpoint_to_use = aws_endpoint_url
                else:  # unknown / gcp
                    logger.debug("Will use GCS endpoint")
                    cmd = [
                        self.s5cmdPath,
                        "--no-sign-request",
                        "--endpoint-url",
                        gcp_endpoint_url,
                        "ls",
                        merged_df.s3_url.values[0],
                    ]
                    process = subprocess.run(
                        cmd, capture_output=True, text=True, check=False
                    )
                    if process.stderr and process.stdout.startswith("ERROR"):
                        logger.debug(
                            "Folder not available in GCP. Manifest appears to be invalid."
                        )
                        if validate_manifest:
                            raise ValueError
                    else:
                        endpoint_to_use = gcp_endpoint_url

        elif (
            provider_specific_urls.empty
            or provider_specific_urls["endpoint"].values[0] == "aws"
        ):
            endpoint_to_use = aws_endpoint_url
        else:
            # TODO: here we assume that the endpoint is GCP; we could check at least the first URL to be sure,
            # but we can take care of this in a more principled way by including GCP bucket directly
            # in the future, see https://github.com/ImagingDataCommons/idc-index/pull/56#discussion_r1582157048
            endpoint_to_use = gcp_endpoint_url

        # Calculate total size
        total_size = merged_df["series_size_MB"].sum()
        total_size = round(total_size, 2)

        # Write a temporary manifest file
        with tempfile.NamedTemporaryFile(mode="w", delete=False) as temp_manifest_file:
            if use_s5cmd_sync and len(os.listdir(downloadDir)) != 0:
                operation = "sync"
            else:
                operation = "cp"
            if dirTemplate is not None:
                # Trailing slash: see download_from_selection. A manifest line
                # for a single instance would otherwise be written under the
                # folder's name.
                destination = merged_df["path"].map(
                    lambda p: self._s5cmd_quoted_path(p.rstrip("/") + "/")
                )
            else:
                destination = self._s5cmd_quoted_path(downloadDir)
            merged_df["s5cmd_cmd"] = (
                operation + " " + merged_df["s3_url"] + " " + destination
            )

            # Combine all commands into a single string with newline separators
            commands = "\n".join(merged_df["s5cmd_cmd"])

            temp_manifest_file.write(commands)

            logger.info("Parsing the manifest is finished. Download will begin soon")

        if dirTemplate is not None:
            list_of_directories = merged_df.path.to_list()
        else:
            list_of_directories = [downloadDir]

        logger.debug(f"list of directories:{list_of_directories}")
        return (
            total_size,
            endpoint_to_use,
            Path(temp_manifest_file.name),
            list_of_directories,
            merged_df[
                ["index_crdc_series_uuid", "s5cmd_cmd", "series_size_MB", "path"]
            ],
        )

    @staticmethod
    def _generate_sql_concat_for_building_directory(dirTemplate, downloadDir):
        # for now, we limit the allowed columns to this list to make sure that all
        # values are guaranteed to be non-empty and to not contain any special characters
        # in the future, we should consider including more attributes
        # also, if we allow any column, we should decide what we would do if the value is NULL
        valid_attributes = [
            "PatientID",
            "collection_id",
            "Modality",
            "StudyInstanceUID",
            "SeriesInstanceUID",
        ]
        valid_separators = ["_", "-", "/"]

        updated_template = dirTemplate

        # validate input template by removing all valid attributes and separators
        for attr in valid_attributes:
            updated_template = updated_template.replace("%" + attr, "")
        for sep in valid_separators:
            updated_template = updated_template.replace(sep, "")

        if updated_template != "":
            logger.error("Invalid download hierarchy template:" + updated_template)
            logger.error(
                "Make sure your template uses only valid attributes and separators"
            )
            logger.error("Valid attributes: " + str(valid_attributes))
            logger.error("Valid separators: " + str(valid_separators))
            raise ValueError

        # split the template into attribute references and separator literals;
        # the download directory is embedded as an escaped string literal, since
        # it may contain characters (such as single quotes) that are special in SQL
        attributes_pattern = "%(" + "|".join(valid_attributes) + ")"
        concat_args = [IDCClient._sql_string_literal(f"{downloadDir}/")]
        for i, token in enumerate(re.split(attributes_pattern, dirTemplate)):
            if i % 2:
                concat_args.append(token)
            elif token:
                concat_args.append(IDCClient._sql_string_literal(token))

        return "CONCAT(" + ", ".join(concat_args) + ")"

    @staticmethod
    def _track_download_progress(
        size_MB: int,
        downloadDir: str,
        process: subprocess.Popen,
        show_progress_bar: bool = True,
        list_of_directories=None,
        progress_callback: Callable[[float, float, str, str], None] = None,
    ):
        logger.debug("Inputs received for tracking download:")
        logger.debug(f"size_MB: {size_MB}")
        logger.debug(f"downloadDir: {downloadDir}")
        logger.debug(f"show_progress_bar: {show_progress_bar}")

        runtime_errors = []

        if show_progress_bar:
            total_size_to_be_downloaded_bytes = size_MB * (10**6)
            initial_size_bytes = 0
            # Calculate the initial size of the directory
            for directory in list_of_directories:
                initial_size_bytes = IDCClient._get_dir_sum_file_size(directory)

            logger.info(
                "Initial size of the directory: %s",
                IDCClient._format_size(initial_size_bytes, size_in_bytes=True),
            )
            logger.info(
                "Approximate size of the files that need to be downloaded: %s",
                IDCClient._format_size(size_MB),
            )

            pbar = None
            if progress_callback is None:
                pbar = tqdm(
                    total=total_size_to_be_downloaded_bytes,
                    unit="B",
                    unit_scale=True,
                    desc="Downloading data",
                )

            while True:
                time.sleep(0.5)
                downloaded_bytes = 0
                for directory in list_of_directories:
                    downloaded_bytes += IDCClient._get_dir_sum_file_size(directory)
                downloaded_bytes -= initial_size_bytes

                if pbar is not None:
                    pbar.n = min(
                        downloaded_bytes, total_size_to_be_downloaded_bytes
                    )  # Prevent the progress bar from exceeding 100%
                    pbar.refresh()

                if progress_callback is not None:
                    progress_callback(
                        min(downloaded_bytes, total_size_to_be_downloaded_bytes),
                        total_size_to_be_downloaded_bytes,
                        "B",
                        "Downloading data",
                    )

                if process.poll() is not None:
                    break
            # Wait for the process to finish
            _, stderr = process.communicate()

            if pbar is not None:
                pbar.close()

        else:
            while process.poll() is None:
                time.sleep(0.5)

    @staticmethod
    def _get_dir_sum_file_size(directory) -> int:
        path = Path(directory)
        sum_file_size = 0
        if path.exists() and path.is_dir():
            for f in path.iterdir():
                if f.is_file():
                    try:
                        sum_file_size += f.stat().st_size
                    except FileNotFoundError:
                        # file must have been removed before we
                        # could get its size
                        pass
        return sum_file_size

    def _parse_s5cmd_sync_output_and_generate_synced_manifest(
        self, stdout, s5cmd_sync_helper_df
    ) -> Path:
        """Parse the output of s5cmd sync --dry-run to extract distinct folders and generate a synced manifest.

        Args:
            output (str): The output of s5cmd sync --dry-run command.
            s5cmd_sync_helper_df: helper df obtained after validation of manifest or filtering of selection, containing a minimum of "index_crdc_series_uuid", "s5cmd_cmd", "series_size_MB", "path" columns

        Returns:
            Path: The path to the generated synced manifest file.
            float: Download size in MB
            list_of_directories: list of directories need to tracked for progress bar
        """
        logger.info("Parsing the s5cmd sync dry run output...")

        stdout_df = pd.DataFrame(stdout.splitlines(), columns=["s5cmd_output"])

        # create a copy of the index
        index_df_copy = self.index

        result_df = s5cmd_sync_helper_df

        # TODO: need to remove the assumption that manifest commands will have 'cp'
        sql = """
            PRAGMA disable_progress_bar;
            WITH
            index_temp AS (
            SELECT
                 index_crdc_series_uuid,
                 s5cmd_cmd,
                 path,
                 series_size_MB
            FROM
                result_df),
            sync_temp AS (
            SELECT
                DISTINCT CONCAT(REGEXP_EXTRACT(s5cmd_output, 'cp (s3://[^/]+/[^/]+)/.*', 1), '/*') AS s3_url,
                REGEXP_EXTRACT(CONCAT(REGEXP_EXTRACT(s5cmd_output, 'cp (s3://[^/]+/[^/]+)/.*', 1), '/*'),'(?:.*?\\/){3}([^\\/?#]+)',1) AS sync_crdc_instance_uuid
            FROM
                stdout_df )
            SELECT
                DISTINCT s5cmd_cmd,
                series_size_MB,
                path
            FROM
                sync_temp
            JOIN
                index_temp
            ON
                index_temp.index_crdc_series_uuid = sync_temp.sync_crdc_instance_uuid
        """
        synced_df = duckdb.query(sql).df()
        sync_size = synced_df["series_size_MB"].sum()
        sync_size_rounded = round(sync_size, 2)

        logger.debug(f"sync_size_rounded: {sync_size_rounded}")

        # Write a temporary manifest file
        with tempfile.NamedTemporaryFile(mode="w", delete=False) as synced_manifest:
            list_of_directories = synced_df.path.to_list()
            commands = "\n".join(synced_df["s5cmd_cmd"])
            synced_manifest.write(commands)

            logger.info("Parsing the s5cmd sync dry run output finished")
        return Path(synced_manifest.name), sync_size_rounded, list_of_directories

    def _s5cmd_run(
        self,
        endpoint_to_use,
        manifest_file,
        total_size,
        downloadDir,
        quiet,
        show_progress_bar,
        use_s5cmd_sync,
        dirTemplate,
        list_of_directories,
        s5cmd_sync_helper_df,
        progress_callback=None,
    ):
        """Executes the s5cmd command to sync files from a given endpoint to a local directory.

        This function first performs a dry run of the s5cmd command to check which files need to be downloaded.
        If there are files to be downloaded, it generates a new manifest file with the files to be synced and
        runs the s5cmd command again to download the files. The progress of the download is tracked and printed
        to the console.

        Args:
            endpoint_to_use (str): The endpoint URL to download the files from.
            manifest_file (str): The path to the manifest file listing the files to be downloaded.
            total_size (float): The total size of the files to be downloaded in MB.
            downloadDir (str): The local directory where the files will be downloaded.
            quiet (bool): If True, suppresses the stdout and stderr of the s5cmd command.
            show_progress_bar (bool): If True, tracks the progress of download.
            use_s5cmd_sync (bool): If True, will use s5cmd sync operation instead of cp when downloadDirectory is not empty; this can significantly improve the download speed if the content is partially downloaded.
            dirTemplate (str): Download directory hierarchy template.
            list_of_directories(list): List of directories need to tracked for progress bar.
            s5cmd_sync_helper_df (df): helper df obtained after validation of manifest or filtering of selection, containing a minimum of "index_crdc_series_uuid", "s5cmd_cmd", "series_size_MB", "path" columns.

        Raises:
            subprocess.CalledProcessError: If the s5cmd command fails.

        Returns:
            None
        """
        logger.debug("running self._s5cmd_run. Inputs received:")
        logger.debug(f"endpoint_to_use: {endpoint_to_use}")
        logger.debug(f"manifest_file: {manifest_file}")
        logger.debug(f"total_size: {total_size}")
        logger.debug(f"downloadDir: {downloadDir}")
        logger.debug(f"quiet: {quiet}")
        logger.debug(f"show_progress_bar: {show_progress_bar}")
        logger.debug(f"use_s5cmd_sync: {use_s5cmd_sync}")
        logger.debug(f"dirTemplate: {dirTemplate}")

        if quiet:
            stdout = subprocess.DEVNULL
            stderr = subprocess.DEVNULL
        else:
            stdout = None
            stderr = None

        if use_s5cmd_sync and len(os.listdir(downloadDir)) != 0:
            logger.debug(
                "Requested progress bar along with s5cmd sync dry run.\
                        Using s5cmd sync dry run as the destination folder is not empty"
            )
            dry_run_cmd = [
                self.s5cmdPath,
                "--no-sign-request",
                "--dry-run",
                "--endpoint-url",
                endpoint_to_use,
                "run",
                manifest_file,
            ]

            process = subprocess.run(
                dry_run_cmd, stdout=subprocess.PIPE, text=True, check=False
            )

            if process.stdout:
                # Some files need to be downloaded
                logger.info(
                    """
stoud from s5cmd sync dry run is not empty. Parsing the output to
evaluate what to download and corresponding size with only series level precision
"""
                )
                (
                    synced_manifest,
                    sync_size,
                    list_of_directories,
                ) = self._parse_s5cmd_sync_output_and_generate_synced_manifest(
                    stdout=process.stdout,
                    s5cmd_sync_helper_df=s5cmd_sync_helper_df,
                )
                logger.info(f"sync_size (MB): {sync_size}")

                cmd = [
                    self.s5cmdPath,
                    "--no-sign-request",
                    "--endpoint-url",
                    endpoint_to_use,
                    "run",
                    synced_manifest,
                ]
                with subprocess.Popen(
                    cmd, stdout=stdout, stderr=stderr, universal_newlines=True
                ) as process:
                    if sync_size < total_size:
                        logger.info(
                            """
Destination folder is not empty and sync size is less than total size.
"""
                        )
                        existing_data_size = round(total_size - sync_size, 2)
                        logger.info(
                            f"Requested total download size is {total_size} MB, \
                                    however at least {existing_data_size} MB is already present,\
                                    so downloading only remaining up to {sync_size} MB\n\
                                    Please note that disk sizes are calculated at series level, \
                                    so if individual files are missing, displayed progress bar may\
                                    not be accurate."
                        )
                        self._track_download_progress(
                            sync_size,
                            downloadDir,
                            process,
                            show_progress_bar,
                            list_of_directories,
                            progress_callback,
                        )
                    else:
                        self._track_download_progress(
                            total_size,
                            downloadDir,
                            process,
                            show_progress_bar,
                            list_of_directories,
                            progress_callback,
                        )
            else:
                logger.info(
                    "It appears that all requested DICOM files are already present in destination folder"
                )
        else:
            logger.info(
                "Not using s5cmd sync as the destination folder is empty or sync or progress bar is not requested"
            )
            cmd = [
                self.s5cmdPath,
                "--no-sign-request",
                "--endpoint-url",
                endpoint_to_use,
                "run",
                manifest_file,
            ]

            # fedorov: did consider-using-with, and decided against it to keep the code more readable
            stderr_log_file = tempfile.NamedTemporaryFile(delete=False)  # pylint: disable=consider-using-with
            logger.debug("Running download command: " + str(cmd))
            with subprocess.Popen(
                cmd,
                stdout=stdout,
                stderr=stderr_log_file,
                universal_newlines=True,
            ) as process:
                self._track_download_progress(
                    total_size,
                    downloadDir,
                    process,
                    show_progress_bar,
                    list_of_directories,
                    progress_callback,
                )

                stderr_log_file.close()

                runtime_errors = []
                with open(stderr_log_file.name) as stderr_log_file:
                    for line in stderr_log_file:
                        if not quiet:
                            logger.info(line)
                        if line.startswith("ERROR"):
                            runtime_errors.append(line)

                Path(stderr_log_file.name).unlink()

                if len(runtime_errors) > 0:
                    logger.error(
                        "Download process failed with the following errors:\n"
                        + "\n".join(runtime_errors)
                    )

                # Check if download process completed successfully
                if process.returncode != 0:
                    logger.error(
                        f"Download process return non-zero exit code: {process.returncode}"
                    )
                else:
                    logger.info("Successfully downloaded files to %s", str(downloadDir))

    @staticmethod
    def _format_size(size, size_in_bytes: bool = False):
        if size_in_bytes:
            size_MB = size / (10**6)
        else:
            size_MB = size
        size_GB = size_MB / 1000
        size_TB = size_GB / 1000

        if size_TB >= 1:
            return f"{round(size_TB, 2)} TB"
        if size_GB >= 1:
            return f"{round(size_GB, 2)} GB"
        if size_MB >= 1:
            return f"{round(size_MB, 2)} MB"
        return f"{round(size, 2)} bytes"

    def download_from_manifest(
        self,
        manifestFile: str,
        downloadDir: str,
        quiet: bool = True,
        validate_manifest: bool = True,
        show_progress_bar: bool = True,
        use_s5cmd_sync: bool = False,
        dirTemplate=DOWNLOAD_HIERARCHY_DEFAULT,
        progress_callback: Callable[[float, float, str, str], None] = None,
    ) -> None:
        """Download the manifest file. In a series of steps, the manifest file
        is first validated to ensure every line contains a valid urls. It then
        gets the total size to be downloaded and runs download process on one
        process and download progress on another process.

        Args:
            manifestFile (str): The path to the manifest file.
            downloadDir (str): The directory to download the files to.
            quiet (bool): If True, suppresses the output of the subprocess. Defaults to True.
            validate_manifest (bool): If True, validates the manifest for any errors. Defaults to True.
            show_progress_bar (bool): If True, tracks the progress of download
            use_s5cmd_sync (bool): If True, will use s5cmd sync operation instead of cp when downloadDirectory is not empty; this can significantly improve the download speed if the content is partially downloaded
            dirTemplate (str): Download directory hierarchy template. This variable defines the folder hierarchy for the organizing the downloaded files in downloadDirectory. Defaults to index.DOWNLOAD_HIERARCHY_DEFAULT set to %collection_id/%PatientID/%StudyInstanceUID/%Modality_%SeriesInstanceUID. The template string can be built using a combination of selected metadata attributes (PatientID, collection_id, Modality, StudyInstanceUID, SeriesInstanceUID) that must be prefixed by '%'. The following special characters can be used as separators: '-' (hyphen), '/' (slash for subdirectories), '_' (underscore). When set to None all files will be downloaded to the download directory with no subdirectories.
            progress_callback: Optional; A callback function that takes four parameters: downloaded_bytes (float), total_bytes (float), unit (str), description (str). This function will be called periodically if show_progress_bar is True to report download progress. If None, a default progress bar will be displayed using tqdm.

        Raises:
            ValueError: If the download directory does not exist.
            IDCClientInsufficientDiskSpaceError: If there is not enough disk space.
        """
        downloadDir = self._check_create_directory(downloadDir)

        # validate the manifest
        (
            total_size,
            endpoint_to_use,
            temp_manifest_file,
            list_of_directories,
            validation_result_df,
        ) = self._validate_update_manifest_and_get_download_size(
            manifestFile=manifestFile,
            downloadDir=downloadDir,
            validate_manifest=validate_manifest,
            use_s5cmd_sync=use_s5cmd_sync,
            dirTemplate=dirTemplate,
        )

        total_size_rounded = round(total_size, 2)
        self._validate_disk_space(downloadDir, total_size)

        self._s5cmd_run(
            endpoint_to_use=endpoint_to_use,
            manifest_file=temp_manifest_file,
            total_size=total_size_rounded,
            downloadDir=downloadDir,
            quiet=quiet,
            show_progress_bar=show_progress_bar,
            use_s5cmd_sync=use_s5cmd_sync,
            dirTemplate=dirTemplate,
            list_of_directories=list_of_directories,
            s5cmd_sync_helper_df=validation_result_df,
            progress_callback=progress_callback,
        )

    def citations_from_manifest(
        self,
        manifestFile: str,
        citation_format: str = CITATION_FORMAT_APA,
    ):
        """Get the list of publications that should be cited/attributed for a cohort defined by a manifest.

        Args:
            manifestFile (str: string containing the path to the manifest file.
            format (str): string containing the format of the citation. Must be one of the following: CITATION_FORMAT_APA, CITATION_FORMAT_BIBTEX, CITATION_FORMAT_JSON. Defaults to CITATION_FORMAT_APA. Can be initialized to the alternative formats as allowed by DOI API, see https://citation.crosscite.org/docs.html#sec-4.

        Returns:
            List of citations in the requested format.
        """
        manifest_df = pd.read_csv(
            manifestFile,
            comment="#",
            skip_blank_lines=True,
            header=None,
            names=["manifest_line"],
        )
        uuid_pattern = r"s3://.*/([^/]+)/\*"
        manifest_df["crdc_series_uuid"] = manifest_df["manifest_line"].str.extract(
            uuid_pattern, expand=False
        )
        index_copy = self.index[["series_aws_url", "SeriesInstanceUID"]].copy()
        index_copy["crdc_series_uuid"] = index_copy["series_aws_url"].str.extract(
            uuid_pattern, expand=False
        )

        result_df = pd.merge(manifest_df, index_copy, on="crdc_series_uuid", how="left")

        return self.citations_from_selection(
            seriesInstanceUID=result_df["SeriesInstanceUID"].tolist(),
            citation_format=citation_format,
        )

    def citations_from_selection(
        self,
        collection_id=None,
        patientId=None,
        studyInstanceUID=None,
        seriesInstanceUID=None,
        citation_format=CITATION_FORMAT_APA,
    ):
        """Get the list of publications that should be cited/attributed for the specific collection, patient (case) ID, study or series UID.

        Args:
            collection_id: string or list of strings containing the values of collection_id to filter by
            patientId: string or list of strings containing the values of PatientID to filter by
            studyInstanceUID (str): string or list of strings containing the values of DICOM StudyInstanceUID to filter by
            seriesInstanceUID: string or list of strings containing the values of DICOM SeriesInstanceUID to filter by
            format: string containing the format of the citation. Must be one of the following: CITATION_FORMAT_APA, CITATION_FORMAT_BIBTEX, CITATION_FORMAT_JSON. Defaults to CITATION_FORMAT_APA. Can be initialized to the alternative formats as allowed by DOI API, see https://citation.crosscite.org/docs.html#sec-4.

        Returns:
            List of citations in the requested format.
        """
        result_df = self._safe_filter_by_selection(
            self.index,
            collection_id=collection_id,
            patientId=patientId,
            studyInstanceUID=studyInstanceUID,
            seriesInstanceUID=seriesInstanceUID,
            sopInstanceUID=None,
            crdc_series_uuid=None,
        )

        citations = []

        if not result_df.empty:
            distinct_dois = result_df["source_DOI"].unique().tolist()

            if len(distinct_dois) == 0:
                logger.error("No DOIs found for the selection.")
                return citations

            # include citation for the currently main IDC publication
            # https://doi.org/10.1148/rg.230180
            distinct_dois.append("10.1148/rg.230180")

            headers = {"accept": citation_format}
            timeout = 30

            for doi in distinct_dois:
                url = "https://dx.doi.org/" + doi

                logger.debug(f"Requesting citation for DOI: {doi}")

                response = requests.get(url, headers=headers, timeout=timeout)

                logger.debug("Received response: " + str(response.status_code))

                if response.status_code == 200:
                    if citation_format == self.CITATION_FORMAT_JSON:
                        citations.append(response.json())
                    else:
                        citations.append(response.text)
                    logger.debug("Received citation: " + citations[-1])

                else:
                    logger.error(f"Failed to get citation for DOI: {url}")
                    logger.error(
                        f"DOI server response status code: {response.status_code}"
                    )

        return citations

    def download_from_selection(
        self,
        downloadDir,
        dry_run=False,
        collection_id=None,
        patientId=None,
        studyInstanceUID=None,
        seriesInstanceUID=None,
        sopInstanceUID=None,
        crdc_series_uuid=None,
        quiet=True,
        show_progress_bar=True,
        use_s5cmd_sync=False,
        dirTemplate=DOWNLOAD_HIERARCHY_DEFAULT,
        source_bucket_location="aws",
        analysis_result_id=None,
        analysis_results="include",
    ):
        """Download the files corresponding to the selection. The filtering will be applied in sequence (but does it matter?) by first selecting the collection(s), followed by
        patient(s), study(studies) and series. If no filtering is applied, all the files will be downloaded.

        analysis_result_id and analysis_results are applied on top of the selection defined by the other
        filters. As an example, collection_id="nlst" with analysis_results="exclude" will download only the
        original images from the NLST collection, collection_id="nlst" with analysis_results="only" will download
        only the series from all of the analysis results that belong to the NLST collection, and collection_id="nlst"
        with analysis_result_id="nlst_sybil" will download only the series from the nlst_sybil analysis result
        that belong to the NLST collection.

        Args:
            downloadDir: string containing the path to the directory to download the files to
            dry_run: calculates the size of the cohort but download does not start
            collection_id: string or list of strings containing the values of collection_id to filter by
            patientId: string or list of strings containing the values of PatientID to filter by
            studyInstanceUID: string or list of strings containing the values of DICOM StudyInstanceUID to filter by
            seriesInstanceUID: string or list of strings containing the values of DICOM SeriesInstanceUID to filter by
            sopInstanceUID: string or list of strings containing the values of DICOM SOPInstanceUID to filter by
            crdc_series_uuid: string or list of strings containing the values of crdc_series_uuid to filter by
            quiet (bool): If True, suppresses the output of the subprocess. Defaults to True
            show_progress_bar (bool): If True, tracks the progress of download
            use_s5cmd_sync (bool): If True, will use s5cmd sync operation instead of cp when downloadDirectory is not empty; this can significantly improve the download speed if the content is partially downloaded
            dirTemplate (str): Download directory hierarchy template. This variable defines the folder hierarchy for the organizing the downloaded files in downloadDirectory. Defaults to index.DOWNLOAD_HIERARCHY_DEFAULT set to %collection_id/%PatientID/%StudyInstanceUID/%Modality_%SeriesInstanceUID. The template string can be built using a combination of selected metadata attributes (PatientID, collection_id, Modality, StudyInstanceUID, SeriesInstanceUID) that must be prefixed by '%'. The following special characters can be used as separators: '-' (hyphen), '/' (slash for subdirectories), '_' (underscore). When set to None all files will be downloaded to the download directory with no subdirectories.
            source_bucket_location: string selecting the provider of the bucket from which the files will be downloaded, allowing to select between Google ('gcs') and AWS ('aws') storage. Defaults to 'aws'.
            analysis_result_id: string or list of strings containing the values of analysis_result_id to filter by. Only the series that belong to the specified analysis result(s) will be downloaded. Cannot be used together with analysis_results="exclude".
            analysis_results (str): Controls whether the series that belong to the analysis results are downloaded. Must be one of the following: "include" - download both the original data and the analysis results (default), "exclude" - download only the original data, "only" - download only the analysis results.
        """
        if source_bucket_location not in ["aws", "gcs"]:
            raise ValueError("source_bucket_location must be either 'aws' or 'gcs'")

        if analysis_results not in ["include", "exclude", "only"]:
            raise ValueError(
                "analysis_results must be one of 'include', 'exclude' or 'only'"
            )

        downloadDir = self._check_create_directory(downloadDir)

        # If SOPInstanceUID(s) are given, we need to join the main index with the instance-level index
        sm_instance_index = None
        if sopInstanceUID:
            if (
                self.sm_instance_index is not None
            ):  # check if instance-level index is installed
                download_df = self.sm_instance_index
                sm_instance_index = self.sm_instance_index
            else:
                logger.error(
                    "Instance-level access not possible because instance-level index not installed."
                )
                raise ValueError(
                    "Instance-level access not possible because instance-level index not installed."
                )
            if use_s5cmd_sync:
                logger.warning(
                    "s5cmd sync is not supported for downloading individual files. Disabling sync."
                )
                use_s5cmd_sync = False
        elif crdc_series_uuid is not None:
            download_df = pd.concat(
                [
                    self.index[
                        [
                            "PatientID",
                            "collection_id",
                            "Modality",
                            "StudyInstanceUID",
                            "SeriesInstanceUID",
                            "crdc_series_uuid",
                            "aws_bucket",
                            "series_size_MB",
                        ]
                    ],
                    self.prior_versions_index[
                        [
                            "PatientID",
                            "collection_id",
                            "Modality",
                            "StudyInstanceUID",
                            "SeriesInstanceUID",
                            "crdc_series_uuid",
                            "aws_bucket",
                            "series_size_MB",
                        ]
                    ],
                ],
            )
        else:
            download_df = self.index

        result_df = self._safe_filter_by_selection(
            download_df,
            collection_id=collection_id,
            patientId=patientId,
            studyInstanceUID=studyInstanceUID,
            seriesInstanceUID=seriesInstanceUID,
            sopInstanceUID=sopInstanceUID,
            crdc_series_uuid=crdc_series_uuid,
        )

        if analysis_result_id is not None or analysis_results != "include":
            if result_df is None:
                result_df = download_df
            result_df = self._filter_by_analysis_results(
                result_df,
                analysis_result_id=analysis_result_id,
                analysis_results=analysis_results,
            )

        if not sopInstanceUID:
            total_size = round(result_df["series_size_MB"].sum(), 2)
        else:
            total_size_bytes = round(result_df["instance_size"].sum(), 2)
            total_size = total_size_bytes / (10**6)

        self._validate_disk_space(downloadDir, total_size)

        if dry_run:
            logger.info(
                "Dry run. Not downloading files. Rerun with dry_run=False to download the files."
            )
            return

        if dirTemplate is not None:
            hierarchy = self._generate_sql_concat_for_building_directory(
                downloadDir=downloadDir,
                dirTemplate=dirTemplate,
            )
        else:
            hierarchy = f"CONCAT({self._sql_string_literal(downloadDir)})"

        if sopInstanceUID:
            sql = f"""
                WITH temp as
                    (
                        SELECT
                            sopInstanceUID
                        FROM
                            result_df
                    )
                SELECT
                    CONCAT('s3://', aws_bucket, '/', crdc_series_uuid,'/*') AS series_aws_url,
                    CONCAT('s3://', aws_bucket, '/', crdc_series_uuid,'/', crdc_instance_uuid, '.dcm') as instance_aws_url,
                    crdc_series_uuid index_crdc_series_uuid,
                    {hierarchy} as path
                FROM
                    temp
                JOIN
                    sm_instance_index using (sopInstanceUID)
                LEFT JOIN
                    index using (seriesInstanceUID)
                """
        else:
            sql = f"""
                WITH temp as
                    (
                        SELECT
                            seriesInstanceUID
                        FROM
                            result_df
                    )
                SELECT
                    CONCAT('s3://',aws_bucket,'/',crdc_series_uuid,'/*') AS series_aws_url,
                    crdc_series_uuid AS index_crdc_series_uuid,
                    series_size_MB,
                    {hierarchy} as path
                FROM
                    temp
                JOIN
                    index using (seriesInstanceUID)
                """
        index = self.index
        result_df = duckdb.query(sql).df()
        # Download the files and make temporary file to store the list of files to download

        with tempfile.NamedTemporaryFile(mode="w", delete=False) as manifest_file:
            # Determine column containing the URL for instance / series-level access
            if sopInstanceUID:
                if "instance_aws_url" not in result_df:
                    result_df["instance_aws_url"] = (
                        result_df["series_aws_url"].str.removesuffix("*")
                        + result_df["crdc_instance_uuid"]
                        + ".dcm"
                    )
                url_column = "instance_aws_url"
            else:
                url_column = "series_aws_url"

            if use_s5cmd_sync and len(os.listdir(downloadDir)) != 0:
                operation = "sync"
            else:
                operation = "cp"
            if dirTemplate is not None:
                # The trailing slash makes s5cmd treat the destination as a
                # directory. Without it, copying a single instance (a source
                # with no wildcard) writes the file under the folder's name.
                destination = result_df["path"].map(
                    lambda p: self._s5cmd_quoted_path(p.rstrip("/") + "/")
                )
            else:
                destination = self._s5cmd_quoted_path(downloadDir)
            result_df["s5cmd_cmd"] = (
                operation + " " + result_df[url_column] + " " + destination
            )

            if source_bucket_location == "gcs":
                self._replace_aws_with_gcp_buckets(result_df, "s5cmd_cmd")

            # Combine all commands into a single string with newline separators
            commands = "\n".join(result_df["s5cmd_cmd"])
            manifest_file.write(commands)

            if dirTemplate is not None:
                list_of_directories = result_df.path.to_list()
            else:
                list_of_directories = [downloadDir]
        logger.debug(
            """
Temporary download manifest is generated and is passed to self._s5cmd_run
"""
        )
        if sopInstanceUID:
            s5cmd_sync_helper_df = None
        else:
            s5cmd_sync_helper_df = result_df[
                ["index_crdc_series_uuid", "s5cmd_cmd", "series_size_MB", "path"]
            ]
        endpoint_url = None
        if source_bucket_location == "aws":
            endpoint_url = aws_endpoint_url
        elif source_bucket_location == "gcs":
            endpoint_url = gcp_endpoint_url
        else:
            raise ValueError("source_bucket_location must be either 'aws' or 'gcs'")
        self._s5cmd_run(
            endpoint_to_use=endpoint_url,
            manifest_file=Path(manifest_file.name),
            total_size=total_size,
            downloadDir=downloadDir,
            quiet=quiet,
            show_progress_bar=show_progress_bar,
            use_s5cmd_sync=use_s5cmd_sync,
            dirTemplate=dirTemplate,
            list_of_directories=list_of_directories,
            s5cmd_sync_helper_df=s5cmd_sync_helper_df,
        )

    def download_dicom_instance(
        self,
        sopInstanceUID,
        downloadDir,
        dry_run=False,
        quiet=True,
        show_progress_bar=True,
        use_s5cmd_sync=False,
        dirTemplate=DOWNLOAD_HIERARCHY_DEFAULT,
        source_bucket_location="aws",
    ) -> None:
        """Download the files corresponding to the sopInstanceUID to the specified directory.

        Args:
            sopInstanceUID: string or list of strings containing the values of DICOM SOPInstanceUID to filter by
            downloadDir: string containing the path to the directory to download the files to
            dry_run: calculates the size of the cohort but download does not start
            quiet (bool): If True, suppresses the output of the subprocess. Defaults to True.
            show_progress_bar (bool): If True, tracks the progress of download
            use_s5cmd_sync (bool): If True, will use s5cmd sync operation instead of cp when downloadDirectory is not empty; this can significantly improve the download speed if the content is partially downloaded
            dirTemplate (str): Download directory hierarchy template. This variable defines the folder hierarchy for the organizing the downloaded files in downloadDirectory. Defaults to index.DOWNLOAD_HIERARCHY_DEFAULT set to %collection_id/%PatientID/%StudyInstanceUID/%Modality_%SeriesInstanceUID. The template string can be built using a combination of selected metadata attributes (PatientID, collection_id, Modality, StudyInstanceUID, SeriesInstanceUID) that must be prefixed by '%'. The following special characters can be used as separators: '-' (hyphen), '/' (slash for subdirectories), '_' (underscore). When set to None all files will be downloaded to the download directory with no subdirectories.
            source_bucket_location: string selecting the provider of the bucket from which the files will be downloaded, allowing to select between Google ('gcs') and AWS ('aws') storage. Defaults to 'aws'.
        Returns: None

        Raises:
            TypeError: If sopInstanceUID(s) passed is(are) not a string or list

        """
        self.download_from_selection(
            downloadDir,
            sopInstanceUID=sopInstanceUID,
            dry_run=dry_run,
            quiet=quiet,
            show_progress_bar=show_progress_bar,
            use_s5cmd_sync=use_s5cmd_sync,
            dirTemplate=dirTemplate,
            source_bucket_location=source_bucket_location,
        )

    def download_dicom_series(
        self,
        seriesInstanceUID,
        downloadDir,
        dry_run=False,
        quiet=True,
        show_progress_bar=True,
        use_s5cmd_sync=False,
        dirTemplate=DOWNLOAD_HIERARCHY_DEFAULT,
        source_bucket_location="aws",
    ) -> None:
        """Download the files corresponding to the seriesInstanceUID to the specified directory.

        Args:
            seriesInstanceUID: string or list of strings containing the values of DICOM SeriesInstanceUID to filter by
            downloadDir: string containing the path to the directory to download the files to
            dry_run: calculates the size of the cohort but download does not start
            quiet (bool): If True, suppresses the output of the subprocess. Defaults to True.
            show_progress_bar (bool): If True, tracks the progress of download
            use_s5cmd_sync (bool): If True, will use s5cmd sync operation instead of cp when downloadDirectory is not empty; this can significantly improve the download speed if the content is partially downloaded
            dirTemplate (str): Download directory hierarchy template. This variable defines the folder hierarchy for the organizing the downloaded files in downloadDirectory. Defaults to index.DOWNLOAD_HIERARCHY_DEFAULT set to %collection_id/%PatientID/%StudyInstanceUID/%Modality_%SeriesInstanceUID. The template string can be built using a combination of selected metadata attributes (PatientID, collection_id, Modality, StudyInstanceUID, SeriesInstanceUID) that must be prefixed by '%'. The following special characters can be used as separators: '-' (hyphen), '/' (slash for subdirectories), '_' (underscore). When set to None all files will be downloaded to the download directory with no subdirectories.
            source_bucket_location: string selecting the provider of the bucket from which the files will be downloaded, allowing to select between Google ('gcs') and AWS ('aws') storage. Defaults to 'aws'.
        Returns: None

        Raises:
            TypeError: If seriesInstanceUID(s) passed is(are) not a string or list

        """
        self.download_from_selection(
            downloadDir,
            seriesInstanceUID=seriesInstanceUID,
            dry_run=dry_run,
            quiet=quiet,
            show_progress_bar=show_progress_bar,
            use_s5cmd_sync=use_s5cmd_sync,
            dirTemplate=dirTemplate,
            source_bucket_location=source_bucket_location,
        )

    def download_dicom_studies(
        self,
        studyInstanceUID,
        downloadDir,
        dry_run=False,
        quiet=True,
        show_progress_bar=True,
        use_s5cmd_sync=False,
        dirTemplate=DOWNLOAD_HIERARCHY_DEFAULT,
        source_bucket_location="aws",
    ) -> None:
        """Download the files corresponding to the studyInstanceUID to the specified directory.

        Args:
            studyInstanceUID: string or list of strings containing the values of DICOM studyInstanceUID to filter by
            downloadDir: string containing the path to the directory to download the files to
            dry_run: calculates the size of the cohort but download does not start
            quiet (bool): If True, suppresses the output of the subprocess. Defaults to True.
            show_progress_bar (bool): If True, tracks the progress of download
            use_s5cmd_sync (bool): If True, will use s5cmd sync operation instead of cp when downloadDirectory is not empty; this can significantly improve the download speed if the content is partially downloaded
            dirTemplate (str): Download directory hierarchy template. This variable defines the folder hierarchy for the organizing the downloaded files in downloadDirectory. Defaults to index.DOWNLOAD_HIERARCHY_DEFAULT set to %collection_id/%PatientID/%StudyInstanceUID/%Modality_%SeriesInstanceUID. The template string can be built using a combination of selected metadata attributes (PatientID, collection_id, Modality, StudyInstanceUID, SeriesInstanceUID) that must be prefixed by '%'. The following special characters can be used as separators: '-' (hyphen), '/' (slash for subdirectories), '_' (underscore). When set to None all files will be downloaded to the download directory with no subdirectories.
            source_bucket_location: string selecting the provider of the bucket from which the files will be downloaded, allowing to select between Google ('gcs') and AWS ('aws') storage. Defaults to 'aws'.
        Returns: None

        Raises:
            TypeError: If seriesInstanceUID(s) passed is(are) not a string or list

        """
        self.download_from_selection(
            downloadDir,
            studyInstanceUID=studyInstanceUID,
            dry_run=dry_run,
            quiet=quiet,
            show_progress_bar=show_progress_bar,
            use_s5cmd_sync=use_s5cmd_sync,
            dirTemplate=dirTemplate,
            source_bucket_location=source_bucket_location,
        )

    def download_dicom_patients(
        self,
        patientId,
        downloadDir,
        dry_run=False,
        quiet=True,
        show_progress_bar=True,
        use_s5cmd_sync=False,
        dirTemplate=DOWNLOAD_HIERARCHY_DEFAULT,
        source_bucket_location="aws",
    ) -> None:
        """Download the files corresponding to the studyInstanceUID to the specified directory.

        Args:
            patientId: string or list of strings containing the values of DICOM patientId to filter by
            downloadDir: string containing the path to the directory to download the files to
            dry_run: calculates the size of the cohort but download does not start
            quiet (bool): If True, suppresses the output of the subprocess. Defaults to True.
            show_progress_bar (bool): If True, tracks the progress of download
            use_s5cmd_sync (bool): If True, will use s5cmd sync operation instead of cp when downloadDirectory is not empty; this can significantly improve the download speed if the content is partially downloaded
            dirTemplate (str): Download directory hierarchy template. This variable defines the folder hierarchy for the organizing the downloaded files in downloadDirectory. Defaults to index.DOWNLOAD_HIERARCHY_DEFAULT set to %collection_id/%PatientID/%StudyInstanceUID/%Modality_%SeriesInstanceUID. The template string can be built using a combination of selected metadata attributes (PatientID, collection_id, Modality, StudyInstanceUID, SeriesInstanceUID) that must be prefixed by '%'. The following special characters can be used as separators: '-' (hyphen), '/' (slash for subdirectories), '_' (underscore). When set to None all files will be downloaded to the download directory with no subdirectories.
            source_bucket_location: string selecting the provider of the bucket from which the files will be downloaded, allowing to select between Google ('gcs') and AWS ('aws') storage. Defaults to 'aws'.

        Returns: None

        Raises:
            TypeError: If patientId(s) passed is(are) not a string or list

        """
        self.download_from_selection(
            downloadDir,
            patientId=patientId,
            dry_run=dry_run,
            quiet=quiet,
            show_progress_bar=show_progress_bar,
            use_s5cmd_sync=use_s5cmd_sync,
            dirTemplate=dirTemplate,
            source_bucket_location=source_bucket_location,
        )

    def download_collection(
        self,
        collection_id,
        downloadDir,
        dry_run=False,
        quiet=True,
        show_progress_bar=True,
        use_s5cmd_sync=False,
        dirTemplate=DOWNLOAD_HIERARCHY_DEFAULT,
        source_bucket_location="aws",
        analysis_results="include",
    ) -> None:
        """Download the files corresponding to the studyInstanceUID to the specified directory.

        Args:
            collection_id: string or list of strings containing the values of DICOM patientId to filter by
            downloadDir: string containing the path to the directory to download the files to
            dry_run: calculates the size of the cohort but download does not start
            quiet (bool): If True, suppresses the output of the subprocess. Defaults to True.
            show_progress_bar (bool): If True, tracks the progress of download
            use_s5cmd_sync (bool): If True, will use s5cmd sync operation instead of cp when downloadDirectory is not empty; this can significantly improve the download speed if the content is partially downloaded
            dirTemplate (str): Download directory hierarchy template. This variable defines the folder hierarchy for the organizing the downloaded files in downloadDirectory. Defaults to index.DOWNLOAD_HIERARCHY_DEFAULT set to %collection_id/%PatientID/%StudyInstanceUID/%Modality_%SeriesInstanceUID. The template string can be built using a combination of selected metadata attributes (PatientID, collection_id, Modality, StudyInstanceUID, SeriesInstanceUID) that must be prefixed by '%'. The following special characters can be used as separators: '-' (hyphen), '/' (slash for subdirectories), '_' (underscore). When set to None all files will be downloaded to the download directory with no subdirectories.
            source_bucket_location: string selecting the provider of the bucket from which the files will be downloaded, allowing to select between Google ('gcs') and AWS ('aws') storage. Defaults to 'aws'.
            analysis_results (str): Controls whether the series that belong to the analysis results are downloaded. Must be one of the following: "include" - download both the original data and the analysis results (default), "exclude" - download only the original data, "only" - download only the analysis results.

        Returns: None

        Raises:
            TypeError: If collection_id(s) passed is(are) not a string or list

        """
        self.download_from_selection(
            downloadDir,
            collection_id=collection_id,
            dry_run=dry_run,
            quiet=quiet,
            show_progress_bar=show_progress_bar,
            use_s5cmd_sync=use_s5cmd_sync,
            dirTemplate=dirTemplate,
            source_bucket_location=source_bucket_location,
            analysis_results=analysis_results,
        )

    def download_analysis_result(
        self,
        analysis_result_id,
        downloadDir,
        dry_run=False,
        quiet=True,
        show_progress_bar=True,
        use_s5cmd_sync=False,
        dirTemplate=DOWNLOAD_HIERARCHY_DEFAULT,
        source_bucket_location="aws",
    ) -> None:
        """Download the files corresponding to the analysis_result_id to the specified directory.

        Args:
            analysis_result_id: string or list of strings containing the values of analysis_result_id to filter by
            downloadDir: string containing the path to the directory to download the files to
            dry_run: calculates the size of the cohort but download does not start
            quiet (bool): If True, suppresses the output of the subprocess. Defaults to True.
            show_progress_bar (bool): If True, tracks the progress of download
            use_s5cmd_sync (bool): If True, will use s5cmd sync operation instead of cp when downloadDirectory is not empty; this can significantly improve the download speed if the content is partially downloaded
            dirTemplate (str): Download directory hierarchy template. This variable defines the folder hierarchy for the organizing the downloaded files in downloadDirectory. Defaults to index.DOWNLOAD_HIERARCHY_DEFAULT set to %collection_id/%PatientID/%StudyInstanceUID/%Modality_%SeriesInstanceUID. The template string can be built using a combination of selected metadata attributes (PatientID, collection_id, Modality, StudyInstanceUID, SeriesInstanceUID) that must be prefixed by '%'. The following special characters can be used as separators: '-' (hyphen), '/' (slash for subdirectories), '_' (underscore). When set to None all files will be downloaded to the download directory with no subdirectories.
            source_bucket_location: string selecting the provider of the bucket from which the files will be downloaded, allowing to select between Google ('gcs') and AWS ('aws') storage. Defaults to 'aws'.

        Returns: None

        Raises:
            TypeError: If analysis_result_id(s) passed is(are) not a string or list

        """
        self.download_from_selection(
            downloadDir,
            analysis_result_id=analysis_result_id,
            dry_run=dry_run,
            quiet=quiet,
            show_progress_bar=show_progress_bar,
            use_s5cmd_sync=use_s5cmd_sync,
            dirTemplate=dirTemplate,
            source_bucket_location=source_bucket_location,
        )

    def sql_query(self, sql_query):
        """Execute SQL query against the table in the index using duckdb.

        Args:
            sql_query: string containing the SQL query to execute.
                Table names available: 'index', 'prior_versions_index',
                and any installed index (e.g., 'sm_index', 'clinical_index').

        Returns:
            pandas dataframe containing the results of the query

        Raises:
            duckdb.Error: any exception that duckdb.query() raises
        """
        logger.debug("Executing SQL query: " + sql_query)

        # Re-register all available indices (handles newly fetched indices)
        for index_name in self.indices_overview:
            df = getattr(self, index_name, None)
            if df is not None:
                self._duckdb_conn.register(index_name, df)

        return self._duckdb_conn.query(sql_query).to_df()
