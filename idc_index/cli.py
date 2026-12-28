"""CLI module for the IDC client.

This module provides command-line interface (CLI) commands to interact with the Imaging Data Commons (IDC) data.
"""

from __future__ import annotations

import logging
from pathlib import Path

import click

from . import index
from .index import IDCClient, IDCClientInsufficientDiskSpaceError

# Set up logging for the CLI module
logging.basicConfig(format="%(asctime)s - %(message)s", level=logging.DEBUG)
logger_cli = logging.getLogger("cli")
logger_cli.setLevel(logging.INFO)


def _get_max_path_length():
    # can make this more robust
    return 260


@click.group()
def idc():
    """`idc` is a command line interface to the API functionality available in idc-index."""


def set_log_level(log_level):
    """Set the logging level for the CLI module.

    Args:
        log_level (str): The logging level to set.
    """
    log_levels = {
        "debug": logging.DEBUG,
        "info": logging.INFO,
        "warning": logging.WARNING,
        "error": logging.ERROR,
        "critical": logging.CRITICAL,
    }
    logging_level = log_levels.get(log_level.lower(), logging.WARNING)
    logger_cli.debug(f"Setting the log level of index.py to {logging_level}")
    index.logger.setLevel(logging_level)
    logger_cli.setLevel(logging_level)


@idc.command()
@click.option(
    "--download-dir",
    required=True,
    type=click.Path(),
    help="Path to the directory to download the files to.",
)
@click.option(
    "--dry-run",
    type=bool,
    default=False,
    help="If set, calculates the size of the cohort but download does not start.",
)
@click.option(
    "--collection-id",
    type=str,
    multiple=True,
    default=None,
    help="Collection ID(s) to filter by.",
)
@click.option(
    "--patient-id",
    type=str,
    multiple=True,
    default=None,
    help="Patient ID(s) to filter by.",
)
@click.option(
    "--study-instance-uid",
    type=str,
    multiple=True,
    default=None,
    help="DICOM StudyInstanceUID(s) to filter by.",
)
@click.option(
    "--series-instance-uid",
    type=str,
    multiple=True,
    default=None,
    help="DICOM SeriesInstanceUID(s) to filter by.",
)
@click.option(
    "--sop-instance-uid",
    type=str,
    multiple=True,
    help=(
        "DICOM SOPInstanceUID(s) for Slide Microscopy (SM) instances. "
        "Repeat the option or separate UIDs with commas. Loads the SM instance index."
    ),
)
@click.option(
    "--crdc-series-uuid",
    type=str,
    multiple=True,
    default=None,
    help="crdc_series_uuid(s) to filter by.",
)
@click.option(
    "--analysis-result-id",
    type=str,
    multiple=True,
    default=None,
    help="analysis_result_id(s) to filter by. Only the series that belong to the specified analysis result(s) will be downloaded. Cannot be combined with --analysis-results exclude.",
)
@click.option(
    "--analysis-results",
    type=click.Choice(["include", "exclude", "only"], case_sensitive=False),
    default="include",
    help="Controls whether the series that belong to analysis results are downloaded: 'include' - download both the original data and the analysis results (default), 'exclude' - download only the original data, 'only' - download only the analysis results.",
)
@click.option(
    "--quiet",
    type=bool,
    default=True,
    help="If set, suppresses the output of the subprocess.",
)
@click.option(
    "--show-progress-bar",
    type=bool,
    default=True,
    help="If set, tracks the progress of download.",
)
@click.option(
    "--use-s5cmd-sync",
    type=bool,
    default=False,
    help="If set, will use s5cmd sync operation instead of cp when downloadDirectory is not empty; this can significantly improve the download speed if the content is partially downloaded.",
)
@click.option(
    "--log-level",
    type=click.Choice(
        ["debug", "info", "warning", "error", "critical"], case_sensitive=False
    ),
    default="info",
    help="Set the logging level for the CLI module.",
)
@click.option(
    "--dir-template",
    type=str,
    default=IDCClient.DOWNLOAD_HIERARCHY_DEFAULT,
    help="Download directory hierarchy template. This variable defines the folder hierarchy for the organizing the downloaded files in downloadDirectory. Defaults to index.DOWNLOAD_HIERARCHY_DEFAULT set to %collection_id/%PatientID/%StudyInstanceUID/%Modality_%SeriesInstanceUID. The template string can be built using a combination of selected metadata attributes (PatientID, collection_id, Modality, StudyInstanceUID, SeriesInstanceUID) that must be prefixed by '%'. The following special characters can be used as separators: '-' (hyphen), '/' (slash for subdirectories), '_' (underscore). When set to empty string (\"\") all files will be downloaded to the download directory with no subdirectories.",
)
def download_from_selection(
    download_dir,
    dry_run,
    collection_id,
    patient_id,
    study_instance_uid,
    series_instance_uid,
    sop_instance_uid,
    crdc_series_uuid,
    analysis_result_id,
    analysis_results,
    quiet,
    show_progress_bar,
    use_s5cmd_sync,
    log_level,
    dir_template,
):
    """Download a selection of collections, patients, studies, series or SM instances.

    The most specific identifier takes precedence. For Slide Microscopy, use
    --sop-instance-uid to select individual files. It cannot be combined with
    --crdc-series-uuid.
    The analysis result filters (--analysis-result-id, --analysis-results) are applied on top
    of the selection defined by the other filters.
    """
    sop_uids = None
    if sop_instance_uid:
        # The API gives crdc_series_uuid precedence over individual instances.
        if crdc_series_uuid:
            raise click.UsageError(
                "--sop-instance-uid cannot be combined with --crdc-series-uuid."
            )
        sop_uids = [uid.strip() for arg in sop_instance_uid for uid in arg.split(",")]
        if not all(sop_uids):
            raise click.BadParameter(
                "SOP instance UIDs must not be empty.", param_hint="--sop-instance-uid"
            )

    # Set the logging level for the CLI module
    set_log_level(log_level)
    # Create an instance of the IDCClient
    client = IDCClient()
    logger_cli.info(f"Downloading from IDC {client.get_idc_version()} index")
    if sop_uids:
        client.fetch_index("sm_instance_index")
    # Parse the input parameters and pass them to IDCClient's download_from_selection method
    collection_id = (
        [cid.strip() for cid in (",".join(collection_id)).split(",")]
        if collection_id
        else None
    )
    patient_id = (
        [pid.strip() for pid in (",".join(patient_id)).split(",")]
        if patient_id
        else None
    )
    study_instance_uid = (
        [uid.strip() for uid in (",".join(study_instance_uid)).split(",")]
        if study_instance_uid
        else None
    )
    series_instance_uid = (
        [uid.strip() for uid in (",".join(series_instance_uid)).split(",")]
        if series_instance_uid
        else None
    )
    crdc_series_uuid = (
        [uid.strip() for uid in (",".join(crdc_series_uuid)).split(",")]
        if crdc_series_uuid
        else None
    )
    analysis_result_id = (
        [aid.strip() for aid in (",".join(analysis_result_id)).split(",")]
        if analysis_result_id
        else None
    )
    logger_cli.debug("Inputs received from cli download:")
    logger_cli.debug(f"collection_id: {collection_id}")
    logger_cli.debug(f"patient_id: {patient_id}")
    logger_cli.debug(f"study_instance_uid: {study_instance_uid}")
    logger_cli.debug(f"series_instance_uid: {series_instance_uid}")
    logger_cli.debug(f"crdc_series_uuid: {crdc_series_uuid}")
    logger_cli.debug(f"analysis_result_id: {analysis_result_id}")
    logger_cli.debug(f"analysis_results: {analysis_results}")
    logger_cli.debug(f"dry_run: {dry_run}")
    logger_cli.debug(f"quiet: {quiet}")
    logger_cli.debug(f"show_progress_bar: {show_progress_bar}")
    logger_cli.debug(f"use_s5cmd_sync: {use_s5cmd_sync}")
    logger_cli.debug(f"dirTemplate: {dir_template}")

    try:
        client.download_from_selection(
            download_dir,
            dry_run=dry_run,
            collection_id=collection_id,
            patientId=patient_id,
            studyInstanceUID=study_instance_uid,
            seriesInstanceUID=series_instance_uid,
            sopInstanceUID=sop_uids,
            crdc_series_uuid=crdc_series_uuid,
            analysis_result_id=analysis_result_id,
            analysis_results=analysis_results.lower(),
            quiet=quiet,
            show_progress_bar=show_progress_bar,
            use_s5cmd_sync=use_s5cmd_sync,
            dirTemplate=dir_template,
        )
    except IDCClientInsufficientDiskSpaceError as e:
        logger_cli.error(e.message)


@idc.command()
@click.option(
    "--manifest-file",
    required=True,
    type=click.Path(),
    help="The path to the manifest file.",
)
@click.option(
    "--download-dir",
    required=True,
    type=click.Path(),
    help="Path to the directory to download the files to.",
)
@click.option(
    "--quiet",
    type=bool,
    default=True,
    help="If set, suppresses the output of the subprocess.",
)
@click.option(
    "--validate-manifest",
    type=bool,
    default=True,
    help="If True, validates the manifest for any errors. Defaults to True.",
)
@click.option(
    "--show-progress-bar",
    type=bool,
    default=True,
    help="If set, tracks the progress of download.",
)
@click.option(
    "--use-s5cmd-sync",
    type=bool,
    default=False,
    help="If set, will use s5cmd sync operation instead of cp when downloadDirectory is not empty; this can significantly improve the download speed if the content is partially downloaded.",
)
@click.option(
    "--log-level",
    type=click.Choice(
        ["debug", "info", "warning", "error", "critical"], case_sensitive=False
    ),
    default="info",
    help="Set the logging level for the CLI module.",
)
@click.option(
    "--dir-template",
    type=str,
    default=IDCClient.DOWNLOAD_HIERARCHY_DEFAULT,
    help="Download directory hierarchy template. This variable defines the folder hierarchy for the organizing the downloaded files in downloadDirectory. Defaults to index.DOWNLOAD_HIERARCHY_DEFAULT set to %collection_id/%PatientID/%StudyInstanceUID/%Modality_%SeriesInstanceUID. The template string can be built using a combination of selected metadata attributes (PatientID, collection_id, Modality, StudyInstanceUID, SeriesInstanceUID) that must be prefixed by '%'. The following special characters can be used as separators: '-' (hyphen), '/' (slash for subdirectories), '_' (underscore). When set to empty string (\"\") all files will be downloaded to the download directory with no subdirectories.",
)
def download_from_manifest(
    manifest_file,
    download_dir,
    quiet,
    validate_manifest,
    show_progress_bar,
    use_s5cmd_sync,
    log_level,
    dir_template,
):
    """Download the manifest file.

    In a series of steps, the manifest file is first validated to ensure every line contains a valid URL.
    It then gets the total size to be downloaded and runs the download process on one
    process and download progress on another process.
    """
    # Set the logging level for the CLI module
    set_log_level(log_level)
    # Create an instance of the IDCClient
    client = IDCClient()
    logger_cli.info(f"Downloading from IDC {client.get_idc_version()} index")
    logger_cli.debug("Inputs received from cli manifest download:")
    logger_cli.debug(f"manifest_file_path: {manifest_file}")
    logger_cli.debug(f"download_dir: {download_dir}")
    logger_cli.debug(f"validate_manifest: {validate_manifest}")
    logger_cli.debug(f"show_progress_bar: {show_progress_bar}")
    logger_cli.debug(f"use_s5cmd_sync: {use_s5cmd_sync}")
    logger_cli.debug(f"dirTemplate: {dir_template}")

    # Call IDCClient's download_from_manifest method with the provided parameters
    try:
        client.download_from_manifest(
            manifestFile=manifest_file,
            downloadDir=download_dir,
            quiet=quiet,
            validate_manifest=validate_manifest,
            show_progress_bar=show_progress_bar,
            use_s5cmd_sync=use_s5cmd_sync,
            dirTemplate=dir_template,
        )
    except IDCClientInsufficientDiskSpaceError as e:
        logger_cli.error(e.message)


@idc.command()
@click.argument(
    "generic_argument",
    type=str,
)
@click.option(
    "--download-dir",
    required=False,
    type=click.Path(),
    help="Path to the directory to download the files to.",
)
@click.option(
    "--dir-template",
    type=str,
    default=IDCClient.DOWNLOAD_HIERARCHY_DEFAULT,
    help="Download directory hierarchy template. This variable defines the folder hierarchy for the organizing the downloaded files in downloadDirectory. Defaults to index.DOWNLOAD_HIERARCHY_DEFAULT set to %collection_id/%PatientID/%StudyInstanceUID/%Modality_%SeriesInstanceUID. The template string can be built using a combination of selected metadata attributes (PatientID, collection_id, Modality, StudyInstanceUID, SeriesInstanceUID) that must be prefixed by '%'. The following special characters can be used as separators: '-' (hyphen), '/' (slash for subdirectories), '_' (underscore). When set to empty string (\"\") all files will be downloaded to the download directory with no subdirectories.",
)
@click.option(
    "--log-level",
    type=click.Choice(
        ["debug", "info", "warning", "error", "critical"], case_sensitive=False
    ),
    default="info",
    help="Set the logging level for the CLI module.",
)
def download(generic_argument, download_dir, dir_template, log_level):
    """Download content given the input parameter.

    Determine whether the input parameter corresponds to a file manifest or a list of collection_id, analysis_result_id, PatientID, StudyInstanceUID, or SeriesInstanceUID values, and download the corresponding files into the current directory. Default parameters will be used for organizing the downloaded files into folder hierarchy. Use `download_from_selection()` and `download_from_manifest()` functions if granular control over the download process is needed.
    """
    # Set the logging level for the CLI module
    set_log_level(log_level)
    # Create an instance of the IDCClient
    client = IDCClient()

    logger_cli.info(f"Downloading from IDC {client.get_idc_version()} index")

    if download_dir:
        download_dir = Path(download_dir)
    else:
        download_dir = Path.cwd()

    try:
        if (
            len(generic_argument) < _get_max_path_length()
            and Path(generic_argument).is_file()
        ):
            # Parse the input parameters and pass them to IDC
            logger_cli.info("Detected manifest file, downloading from manifest.")
            client.download_from_manifest(
                generic_argument, downloadDir=download_dir, dirTemplate=dir_template
            )
        # this is not a file manifest
        else:
            # Whitespace is not valid in any of the identifiers, and would otherwise
            # cause the affected IDs to be silently skipped
            if any(c.isspace() for c in generic_argument):
                raise click.BadParameter(
                    "Whitespace is not allowed in the list of identifiers. Separate "
                    "multiple values with commas only (e.g., 'id1,id2,id3'). If you "
                    "intended to pass a manifest file, check that the file exists.",
                    param_hint="GENERIC_ARGUMENT",
                )

            # Split the input string and filter out any empty values
            item_ids = [item for item in generic_argument.split(",") if item]

            if not item_ids:
                logger_cli.error("No valid IDs provided.")

            index_df = client.index

            def check_and_download(column_name, item_ids, download_dir, kwarg_name):
                matches = index_df[column_name].isin(item_ids)
                matched_ids = index_df[column_name][matches].unique().tolist()
                if not matched_ids:
                    return False
                unmatched_ids = list(set(item_ids) - set(matched_ids))
                if unmatched_ids:
                    logger_cli.debug(
                        f"Partial match for {column_name}: matched {matched_ids}, unmatched {unmatched_ids}"
                    )
                logger_cli.info(f"Identified matching {column_name}: {matched_ids}")
                client.download_from_selection(
                    **{
                        kwarg_name: matched_ids,
                        "downloadDir": download_dir,
                        "dirTemplate": dir_template,
                    }
                )
                return True

            matches_found = 0
            matches_found += check_and_download(
                "collection_id", item_ids, download_dir, "collection_id"
            )
            matches_found += check_and_download(
                "analysis_result_id", item_ids, download_dir, "analysis_result_id"
            )
            matches_found += check_and_download(
                "PatientID", item_ids, download_dir, "patientId"
            )
            matches_found += check_and_download(
                "StudyInstanceUID", item_ids, download_dir, "studyInstanceUID"
            )
            matches_found += check_and_download(
                "SeriesInstanceUID", item_ids, download_dir, "seriesInstanceUID"
            )
            matches_found += check_and_download(
                "crdc_series_uuid", item_ids, download_dir, "crdc_series_uuid"
            )
            if not matches_found:
                logger_cli.error(
                    "None of the values passed matched any of the identifiers: collection_id, analysis_result_id, PatientID, StudyInstanceUID, SeriesInstanceUID, crdc_series_uuid."
                )
    except IDCClientInsufficientDiskSpaceError as e:
        logger_cli.error(e.message)


if __name__ == "__main__":
    idc()
