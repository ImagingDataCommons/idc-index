from __future__ import annotations

import logging
import os
import tempfile
import unittest
from itertools import product
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

import pandas as pd
import pytest
import requests
from click.testing import CliRunner
from idc_index import IDCClient, IDCClientInsufficientDiskSpaceError, cli

# Run tests using the following command from the root of the repository:
# python -m unittest -vv tests/idcindex.py
#
# run specific tests with this:
# pytest ./tests/idcindex.py::TestIDCClient.test_download_dicom_instance

logging.basicConfig(level=logging.DEBUG)


def remote_file_exists(url):
    try:
        response = requests.head(url, allow_redirects=True)
        # Check if the status code indicates success
        return response.status_code == 200
    except requests.RequestException as e:
        # Handle any exceptions (e.g., network issues)
        print(f"An error occurred: {e}")
        return False


@pytest.fixture(autouse=True)
def _change_test_dir(request, monkeypatch):
    monkeypatch.chdir(request.fspath.dirname)


class TestIDCClient(unittest.TestCase):
    def setUp(self):
        self.client = IDCClient()
        self.download_from_manifest = cli.download_from_manifest
        self.download_from_selection = cli.download_from_selection
        self.download = cli.download

        logger = logging.getLogger("idc_index")
        logger.setLevel(logging.DEBUG)

    def test_get_collections(self):
        collections = self.client.get_collections()
        self.assertIsNotNone(collections)

    def test_get_idc_version(self):
        idc_version = self.client.get_idc_version()
        self.assertIsNotNone(idc_version)
        self.assertTrue(idc_version.startswith("v"))

    def test_get_patients(self):
        # Define the values for each optional parameter
        output_format_values = ["list", "dict", "df"]
        collection_id_values = [
            "htan_ohsu",
            ["ct_phantom4radiomics", "cmb_gec"],
        ]

        # Test each combination
        for collection_id in collection_id_values:
            for output_format in output_format_values:
                patients = self.client.get_patients(
                    collection_id=collection_id, outputFormat=output_format
                )

                # Check if the output format matches the expected type
                if output_format == "list":
                    self.assertIsInstance(patients, list)
                    self.assertTrue(bool(patients))  # Check that the list is not empty
                elif output_format == "dict":
                    self.assertTrue(
                        isinstance(patients, dict)
                        or (
                            isinstance(patients, list)
                            and all(isinstance(i, dict) for i in patients)
                        )
                    )  # Check that the output is either a dictionary or a list of dictionaries
                    self.assertTrue(
                        bool(patients)
                    )  # Check that the output is not empty
                elif output_format == "df":
                    self.assertIsInstance(patients, pd.DataFrame)
                    self.assertFalse(
                        patients.empty
                    )  # Check that the DataFrame is not empty

    def test_get_studies(self):
        # Define the values for each optional parameter
        output_format_values = ["list", "dict", "df"]
        patient_id_values = ["PCAMPMRI-00001", ["PCAMPMRI-00001", "NoduleLayout_1"]]

        # Test each combination
        for patient_id in patient_id_values:
            for output_format in output_format_values:
                studies = self.client.get_dicom_studies(
                    patientId=patient_id, outputFormat=output_format
                )

                # Check if the output format matches the expected type
                if output_format == "list":
                    self.assertIsInstance(studies, list)
                    self.assertTrue(bool(studies))  # Check that the list is not empty
                elif output_format == "dict":
                    self.assertTrue(
                        isinstance(studies, dict)
                        or (
                            isinstance(studies, list)
                            and all(isinstance(i, dict) for i in studies)
                        )
                    )  # Check that the output is either a dictionary or a list of dictionaries
                    self.assertTrue(bool(studies))  # Check that the output is not empty
                elif output_format == "df":
                    self.assertIsInstance(studies, pd.DataFrame)
                    self.assertFalse(
                        studies.empty
                    )  # Check that the DataFrame is not empty

    def test_get_series(self):
        """
        Query used for selecting the smallest series/studies:

        SELECT
            StudyInstanceUID,
            ARRAY_AGG(DISTINCT(collection_id)) AS collection,
            ARRAY_AGG(DISTINCT(series_aws_url)) AS aws_url,
            ARRAY_AGG(DISTINCT(series_gcs_url)) AS gcs_url,
            COUNT(DISTINCT(SOPInstanceUID)) AS num_instances,
            SUM(instance_size) AS series_size
        FROM
            `bigquery-public-data.idc_current.dicom_all`
        GROUP BY
            StudyInstanceUID
        HAVING
            num_instances > 2
        ORDER BY
            series_size asc
        LIMIT
            10
        """
        # Define the values for each optional parameter
        output_format_values = ["list", "dict", "df"]
        study_instance_uid_values = [
            "1.3.6.1.4.1.14519.5.2.1.6279.6001.175012972118199124641098335511",
            [
                "1.3.6.1.4.1.14519.5.2.1.1239.1759.691327824408089993476361149761",
                "1.3.6.1.4.1.14519.5.2.1.1239.1759.272272273744698671736205545239",
            ],
        ]

        # Test each combination
        for study_instance_uid in study_instance_uid_values:
            for output_format in output_format_values:
                series = self.client.get_dicom_series(
                    studyInstanceUID=study_instance_uid, outputFormat=output_format
                )

                # Check if the output format matches the expected type
                if output_format == "list":
                    self.assertIsInstance(series, list)
                    self.assertTrue(bool(series))  # Check that the list is not empty
                elif output_format == "dict":
                    self.assertTrue(
                        isinstance(series, dict)
                        or (
                            isinstance(series, list)
                            and all(isinstance(i, dict) for i in series)
                        )
                    )  # Check that the output is either a dictionary or a list of dictionaries
                elif output_format == "df":
                    self.assertIsInstance(series, pd.DataFrame)
                    self.assertFalse(
                        series.empty
                    )  # Check that the DataFrame is not empty

    def test_download_dicom_series(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            self.client.download_dicom_series(
                seriesInstanceUID="1.3.6.1.4.1.14519.5.2.1.7695.1700.153974929648969296590126728101",
                downloadDir=temp_dir,
            )
            self.assertEqual(sum([len(files) for r, d, files in os.walk(temp_dir)]), 3)

    def test_download_dicom_instance(self):
        self.client.fetch_index("sm_instance_index")
        with tempfile.TemporaryDirectory() as temp_dir:
            self.client.download_dicom_instance(
                sopInstanceUID="1.3.6.1.4.1.5962.99.1.528744472.1087975700.1641206284312.14.0",
                downloadDir=temp_dir,
            )

            files = [os.path.join(r, f) for r, d, fs in os.walk(temp_dir) for f in fs]
            self.assertEqual(len(files), 1)
            # the instance is saved inside its series folder, not as a file
            # named after that folder
            self.assertTrue(files[0].endswith(".dcm"))
            self.assertTrue(
                os.path.basename(os.path.dirname(files[0])).startswith("SM_")
            )

    def test_download_dicom_series_gcs(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            self.client.download_dicom_series(
                seriesInstanceUID="1.3.6.1.4.1.14519.5.2.1.7695.1700.153974929648969296590126728101",
                downloadDir=temp_dir,
                source_bucket_location="gcs",
            )
            self.assertEqual(sum([len(files) for r, d, files in os.walk(temp_dir)]), 3)

    def test_download_dicom_instance_gcs(self):
        self.client.fetch_index("sm_instance_index")
        with tempfile.TemporaryDirectory() as temp_dir:
            self.client.download_dicom_instance(
                sopInstanceUID="1.3.6.1.4.1.5962.99.1.528744472.1087975700.1641206284312.14.0",
                downloadDir=temp_dir,
                source_bucket_location="gcs",
            )

            files = [os.path.join(r, f) for r, d, fs in os.walk(temp_dir) for f in fs]
            self.assertEqual(len(files), 1)
            # the instance is saved inside its series folder, not as a file
            # named after that folder
            self.assertTrue(files[0].endswith(".dcm"))
            self.assertTrue(
                os.path.basename(os.path.dirname(files[0])).startswith("SM_")
            )

    def test_download_with_template(self):
        dirTemplateValues = [
            None,
            "%collection_id_%PatientID/%Modality-%StudyInstanceUID%SeriesInstanceUID",
            "%collection_id%PatientID-%Modality_%StudyInstanceUID/%SeriesInstanceUID",
            "%collection_id-%PatientID_%Modality/%StudyInstanceUID-%SeriesInstanceUID",
            "%collection_id_%PatientID/%Modality/%StudyInstanceUID_%SeriesInstanceUID",
        ]
        for template in dirTemplateValues:
            with tempfile.TemporaryDirectory() as temp_dir:
                self.client.download_from_selection(
                    downloadDir=temp_dir,
                    studyInstanceUID="1.3.6.1.4.1.14519.5.2.1.7695.1700.114861588187429958687900856462",
                    dirTemplate=template,
                )
                self.assertEqual(
                    sum([len(files) for r, d, files in os.walk(temp_dir)]), 3
                )

    def test_download_to_dir_with_quotes(self):
        # https://github.com/ImagingDataCommons/idc-index/issues/166
        # double quotes are not allowed in file names on Windows
        dir_name = "Queen's" if os.name == "nt" else 'Queen\'s "dir"'
        dirTemplateValues = [None, IDCClient.DOWNLOAD_HIERARCHY_DEFAULT]
        for template, use_s5cmd_sync in product(dirTemplateValues, [False, True]):
            with tempfile.TemporaryDirectory() as temp_dir:
                download_dir = os.path.join(temp_dir, dir_name)
                # download twice when syncing, so that the destination is not empty
                for _ in range(2 if use_s5cmd_sync else 1):
                    self.client.download_from_selection(
                        downloadDir=download_dir,
                        studyInstanceUID="1.3.6.1.4.1.14519.5.2.1.7695.1700.114861588187429958687900856462",
                        dirTemplate=template,
                        use_s5cmd_sync=use_s5cmd_sync,
                    )
                self.assertEqual(
                    sum([len(files) for r, d, files in os.walk(download_dir)]), 3
                )

            with tempfile.TemporaryDirectory() as temp_dir:
                download_dir = os.path.join(temp_dir, dir_name)
                for _ in range(2 if use_s5cmd_sync else 1):
                    self.client.download_from_manifest(
                        manifestFile="./study_manifest_aws.s5cmd",
                        downloadDir=download_dir,
                        validate_manifest=True,
                        dirTemplate=template,
                        use_s5cmd_sync=use_s5cmd_sync,
                    )
                self.assertEqual(
                    sum([len(files) for r, d, files in os.walk(download_dir)]), 9
                )

    def test_download_from_selection(self):
        # Define the values for each optional parameter
        dry_run_values = [True, False]
        quiet_values = [True, False]
        show_progress_bar_values = [True, False]
        use_s5cmd_sync_values = [True, False]

        # Generate all combinations of optional parameters
        combinations = product(
            dry_run_values,
            quiet_values,
            show_progress_bar_values,
            use_s5cmd_sync_values,
        )

        # Test each combination
        for (
            dry_run,
            quiet,
            show_progress_bar,
            use_s5cmd_sync,
        ) in combinations:
            with tempfile.TemporaryDirectory() as temp_dir:
                self.client.download_from_selection(
                    downloadDir=temp_dir,
                    dry_run=dry_run,
                    patientId=None,
                    studyInstanceUID="1.3.6.1.4.1.14519.5.2.1.7695.1700.114861588187429958687900856462",
                    seriesInstanceUID=None,
                    quiet=quiet,
                    show_progress_bar=show_progress_bar,
                    use_s5cmd_sync=use_s5cmd_sync,
                )

                if not dry_run:
                    self.assertNotEqual(len(os.listdir(temp_dir)), 0)

    def test_sql_queries(self):
        df = self.client.sql_query("SELECT DISTINCT(collection_id) FROM index")

        self.assertIsNotNone(df)

    def test_sql_query_all_indices(self):
        """Test that all discovered indices are queryable via sql_query after fetching."""
        # Iterate over all indices discovered in indices_overview
        for index_name in self.client.indices_overview:
            with self.subTest(index_name=index_name):
                # Fetch the index (handles both downloading and loading from disk)
                self.client.fetch_index(index_name)

                # Verify the index is queryable
                df = self.client.sql_query(f"SELECT COUNT(*) FROM {index_name}")
                self.assertIsNotNone(df)
                self.assertEqual(len(df), 1)  # COUNT(*) returns single row

    def test_download_from_aws_manifest(self):
        # Define the values for each optional parameter
        quiet_values = [True, False]
        validate_manifest_values = [True, False]
        show_progress_bar_values = [True, False]
        use_s5cmd_sync_values = [True, False]
        dirTemplateValues = [
            None,
            "%collection_id/%PatientID/%Modality/%StudyInstanceUID/%SeriesInstanceUID",
            "%collection_id%PatientID%Modality%StudyInstanceUID%SeriesInstanceUID",
        ]
        # Generate all combinations of optional parameters
        combinations = product(
            quiet_values,
            validate_manifest_values,
            show_progress_bar_values,
            use_s5cmd_sync_values,
            dirTemplateValues,
        )
        # Test each combination
        for (
            quiet,
            validate_manifest,
            show_progress_bar,
            use_s5cmd_sync,
            dirTemplate,
        ) in combinations:
            with tempfile.TemporaryDirectory() as temp_dir:
                self.client.download_from_manifest(
                    manifestFile="./study_manifest_aws.s5cmd",
                    downloadDir=temp_dir,
                    quiet=quiet,
                    validate_manifest=validate_manifest,
                    show_progress_bar=show_progress_bar,
                    use_s5cmd_sync=use_s5cmd_sync,
                    dirTemplate=dirTemplate,
                )

                if sum([len(files) for _, _, files in os.walk(temp_dir)]) != 9:
                    print(
                        f"Failed for {quiet} {validate_manifest} {show_progress_bar} {use_s5cmd_sync} {dirTemplate}"
                    )
                    self.assertFalse(True)

    def test_download_from_gcp_manifest(self):
        # Define the values for each optional parameter
        quiet_values = [True, False]
        validate_manifest_values = [True, False]
        show_progress_bar_values = [True, False]
        use_s5cmd_sync_values = [True, False]
        dirTemplateValues = [
            None,
            "%collection_id/%PatientID/%Modality/%StudyInstanceUID/%SeriesInstanceUID",
            "%collection_id_%PatientID_%Modality_%StudyInstanceUID_%SeriesInstanceUID",
        ]
        # Generate all combinations of optional parameters
        combinations = product(
            quiet_values,
            validate_manifest_values,
            show_progress_bar_values,
            use_s5cmd_sync_values,
            dirTemplateValues,
        )

        # Test each combination
        for (
            quiet,
            validate_manifest,
            show_progress_bar,
            use_s5cmd_sync,
            dirTemplate,
        ) in combinations:
            with tempfile.TemporaryDirectory() as temp_dir:
                self.client.download_from_manifest(
                    manifestFile="./study_manifest_gcs.s5cmd",
                    downloadDir=temp_dir,
                    quiet=quiet,
                    validate_manifest=validate_manifest,
                    show_progress_bar=show_progress_bar,
                    use_s5cmd_sync=use_s5cmd_sync,
                    dirTemplate=dirTemplate,
                )

                self.assertEqual(
                    sum([len(files) for r, d, files in os.walk(temp_dir)]), 9
                )

    def test_download_from_bogus_manifest(self):
        # Define the values for each optional parameter
        quiet_values = [True, False]
        validate_manifest_values = [True, False]
        show_progress_bar_values = [True, False]
        use_s5cmd_sync_values = [True, False]

        # Generate all combinations of optional parameters
        combinations = product(
            quiet_values,
            validate_manifest_values,
            show_progress_bar_values,
            use_s5cmd_sync_values,
        )

        # Test each combination
        for (
            quiet,
            validate_manifest,
            show_progress_bar,
            use_s5cmd_sync,
        ) in combinations:
            with tempfile.TemporaryDirectory() as temp_dir:
                self.client.download_from_manifest(
                    manifestFile="./study_manifest_bogus.s5cmd",
                    downloadDir=temp_dir,
                    quiet=quiet,
                    validate_manifest=validate_manifest,
                    show_progress_bar=show_progress_bar,
                    use_s5cmd_sync=use_s5cmd_sync,
                )

                self.assertEqual(len(os.listdir(temp_dir)), 0)

    """
    disabling these tests due to a consistent server timeout issue
    def test_citations(self):
        citations = self.client.citations_from_selection(
            collection_id="tcga_gbm",
            citation_format=index.IDCClient.CITATION_FORMAT_APA,
        )
        self.assertIsNotNone(citations)

        citations = self.client.citations_from_selection(
            seriesInstanceUID="1.3.6.1.4.1.14519.5.2.1.7695.4164.588007658875211151397302775781",
            citation_format=index.IDCClient.CITATION_FORMAT_BIBTEX,
        )
        self.assertIsNotNone(citations)

        citations = self.client.citations_from_selection(
            studyInstanceUID="1.2.840.113654.2.55.174144834924218414213677353968537663991",
            citation_format=index.IDCClient.CITATION_FORMAT_BIBTEX,
        )
        self.assertIsNotNone(citations)

        citations = self.client.citations_from_manifest("./study_manifest_aws.s5cmd")
        self.assertIsNotNone(citations)
    """

    def test_cli_download_from_selection(self):
        runner = CliRunner()
        with tempfile.TemporaryDirectory() as temp_dir:
            result = runner.invoke(
                self.download_from_selection,
                [
                    "--download-dir",
                    temp_dir,
                    "--dry-run",
                    False,
                    "--quiet",
                    True,
                    "--show-progress-bar",
                    True,
                    "--use-s5cmd-sync",
                    False,
                    "--study-instance-uid",
                    "1.3.6.1.4.1.14519.5.2.1.7695.1700.114861588187429958687900856462",
                ],
            )
            assert len(os.listdir(temp_dir)) != 0

    def _get_selection_manifest_urls(self, **kwargs):
        # run download_from_selection without downloading, return the URLs
        # from the generated s5cmd manifest
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(IDCClient, "_s5cmd_run") as mock_s5cmd_run,
        ):
            self.client.download_from_selection(downloadDir=temp_dir, **kwargs)
            manifest_file = mock_s5cmd_run.call_args.kwargs["manifest_file"]
            lines = manifest_file.read_text().splitlines()
            manifest_file.unlink()
        return {line.split(" ")[1] for line in lines}

    def _get_series_urls(self, sql_where):
        df = self.client.sql_query(
            f"SELECT series_aws_url FROM index WHERE {sql_where}"
        )
        return set(df["series_aws_url"])

    def test_download_from_selection_analysis_results(self):
        # lung_phantom (~1 GB) contains both the original images and the qin_lungct_seg
        # analysis result; keep the selection small, since download_from_selection checks
        # that it fits on disk even though the download itself is mocked
        urls = self._get_selection_manifest_urls(collection_id="lung_phantom")
        assert urls == self._get_series_urls("collection_id = 'lung_phantom'")

        urls = self._get_selection_manifest_urls(
            collection_id="lung_phantom", analysis_results="exclude"
        )
        assert urls == self._get_series_urls(
            "collection_id = 'lung_phantom' AND analysis_result_id IS NULL"
        )

        urls = self._get_selection_manifest_urls(
            collection_id="lung_phantom", analysis_results="only"
        )
        assert urls == self._get_series_urls(
            "collection_id = 'lung_phantom' AND analysis_result_id IS NOT NULL"
        )

        urls = self._get_selection_manifest_urls(analysis_result_id="qiba_volct_1b")
        assert urls == self._get_series_urls("analysis_result_id = 'qiba_volct_1b'")

        # analysis result spanning multiple collections, restricted to one collection
        urls = self._get_selection_manifest_urls(
            collection_id="breast_diagnosis",
            analysis_result_id=["dicom_sr_breast_clinical"],
        )
        assert urls == self._get_series_urls(
            "collection_id = 'breast_diagnosis' AND analysis_result_id = 'dicom_sr_breast_clinical'"
        )

    def test_download_from_selection_analysis_results_errors(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with pytest.raises(ValueError, match="analysis_results"):
                self.client.download_from_selection(
                    downloadDir=temp_dir,
                    analysis_result_id="qiba_volct_1b",
                    analysis_results="exclude",
                )
            with pytest.raises(ValueError, match="analysis_results must be one of"):
                self.client.download_from_selection(
                    downloadDir=temp_dir,
                    collection_id="lung_phantom",
                    analysis_results="bogus",
                )
            # qin_prostate_repeatability does not have any analysis results
            with pytest.raises(ValueError, match="None of the series"):
                self.client.download_from_selection(
                    downloadDir=temp_dir,
                    collection_id="qin_prostate_repeatability",
                    analysis_results="only",
                )
            with pytest.raises(ValueError, match="No data found"):
                self.client.download_from_selection(
                    downloadDir=temp_dir, analysis_result_id="bogus_analysis_result"
                )
            # analysis result does not overlap with the selected collection
            with pytest.raises(ValueError, match="No series from analysis_result_id"):
                self.client.download_from_selection(
                    downloadDir=temp_dir,
                    collection_id="lung_phantom",
                    analysis_result_id="prostatex_targets",
                )
            with pytest.raises(TypeError):
                self.client.download_from_selection(
                    downloadDir=temp_dir, analysis_result_id=123
                )

    def test_download_analysis_result(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            self.client.download_analysis_result(
                analysis_result_id="prostatex_targets", downloadDir=temp_dir
            )
            expected_count = self.client.sql_query(
                "SELECT SUM(instanceCount) AS n FROM index WHERE analysis_result_id = 'prostatex_targets'"
            )["n"][0]
            assert (
                sum([len(files) for r, d, files in os.walk(temp_dir)]) == expected_count
            )

    def test_download_collection_without_analysis_results(self):
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(IDCClient, "_s5cmd_run") as mock_s5cmd_run,
        ):
            self.client.download_collection(
                "lung_phantom", temp_dir, analysis_results="exclude"
            )
            manifest_file = mock_s5cmd_run.call_args.kwargs["manifest_file"]
            urls = {
                line.split(" ")[1] for line in manifest_file.read_text().splitlines()
            }
            manifest_file.unlink()
        assert urls == self._get_series_urls(
            "collection_id = 'lung_phantom' AND analysis_result_id IS NULL"
        )

    def test_cli_download_from_selection_analysis_results(self):
        runner = CliRunner()
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(IDCClient, "download_from_selection") as mock_download,
        ):
            result = runner.invoke(
                self.download_from_selection,
                [
                    "--download-dir",
                    temp_dir,
                    "--collection-id",
                    "lung_phantom",
                    "--analysis-results",
                    "exclude",
                ],
            )
            assert result.exit_code == 0
            kwargs = mock_download.call_args.kwargs
            assert kwargs["collection_id"] == ["lung_phantom"]
            assert kwargs["analysis_results"] == "exclude"
            assert kwargs["analysis_result_id"] is None

            result = runner.invoke(
                self.download_from_selection,
                [
                    "--download-dir",
                    temp_dir,
                    "--analysis-result-id",
                    "qiba_volct_1b,prostatex_targets",
                ],
            )
            assert result.exit_code == 0
            kwargs = mock_download.call_args.kwargs
            assert kwargs["analysis_result_id"] == [
                "qiba_volct_1b",
                "prostatex_targets",
            ]
            assert kwargs["analysis_results"] == "include"

    def test_cli_download_analysis_result(self):
        runner = CliRunner()
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(IDCClient, "download_from_selection") as mock_download,
        ):
            result = runner.invoke(
                self.download, ["prostatex_targets", "--download-dir", temp_dir]
            )
            assert result.exit_code == 0
            assert mock_download.call_count == 1
            assert mock_download.call_args.kwargs["analysis_result_id"] == [
                "prostatex_targets"
            ]

    def test_cli_download_from_manifest(self):
        runner = CliRunner()
        with tempfile.TemporaryDirectory() as temp_dir:
            result = runner.invoke(
                self.download_from_manifest,
                [
                    "--manifest-file",
                    "./study_manifest_aws.s5cmd",
                    "--download-dir",
                    temp_dir,
                    "--quiet",
                    True,
                    "--show-progress-bar",
                    True,
                    "--use-s5cmd-sync",
                    False,
                ],
            )
            assert len(os.listdir(temp_dir)) != 0

    def test_singleton_attribute(self):
        # singleton, initialized on first use
        i1 = IDCClient.client()
        i2 = IDCClient.client()

        # new instances created via constructor (through init)
        i3 = IDCClient()
        i4 = self.client

        # all must be not none
        assert i1 is not None
        assert i2 is not None
        assert i3 is not None
        assert i4 is not None

        # singletons must return the same instance
        assert i1 == i2

        # new instances must be different
        assert i1 != i3
        assert i1 != i4
        assert i3 != i4

        # all must be instances of IDCClient
        assert isinstance(i1, IDCClient)
        assert isinstance(i2, IDCClient)
        assert isinstance(i3, IDCClient)
        assert isinstance(i4, IDCClient)

    def test_cli_download(self):
        runner = CliRunner()
        for item_id in [
            # StudyInstanceUID:
            "1.3.6.1.4.1.14519.5.2.1.7695.1700.114861588187429958687900856462",
            # crdc_series_uuid:
            "e5c5c71d-62c4-4c50-a8a9-b6799c7f8dea",
        ]:
            with tempfile.TemporaryDirectory() as temp_dir:
                result = runner.invoke(
                    self.download,
                    [item_id, "--download-dir", str(Path(temp_dir).resolve())],
                )
                assert result.exit_code == 0
                assert len(os.listdir(temp_dir)) != 0

    def test_cli_download_whitespace_in_ids(self):
        runner = CliRunner()
        for item_ids in [
            "VS-MC-RC-054, VS-MC-RC-069",
            "VS-MC-RC-054 VS-MC-RC-069",
            "VS-MC-RC-054,\tVS-MC-RC-069",
        ]:
            with tempfile.TemporaryDirectory() as temp_dir:
                result = runner.invoke(
                    self.download,
                    [item_ids, "--download-dir", str(Path(temp_dir).resolve())],
                )
                assert result.exit_code != 0
                assert "Whitespace is not allowed" in result.output
                assert len(os.listdir(temp_dir)) == 0

    def test_prior_version_manifest(self):
        # Define the values for each optional parameter
        quiet_values = [True, False]
        validate_manifest_values = [True, False]
        show_progress_bar_values = [True, False]
        use_s5cmd_sync_values = [True, False]
        dirTemplateValues = [
            None,
            "%collection_id/%PatientID/%Modality/%StudyInstanceUID/%SeriesInstanceUID",
            "%collection_id_%PatientID_%Modality_%StudyInstanceUID_%SeriesInstanceUID",
        ]
        # Generate all combinations of optional parameters
        combinations = product(
            quiet_values,
            validate_manifest_values,
            show_progress_bar_values,
            use_s5cmd_sync_values,
            dirTemplateValues,
        )

        # Test each combination
        for (
            quiet,
            validate_manifest,
            show_progress_bar,
            use_s5cmd_sync,
            dirTemplate,
        ) in combinations:
            with tempfile.TemporaryDirectory() as temp_dir:
                self.client.download_from_manifest(
                    manifestFile="./prior_version_manifest.s5cmd",
                    downloadDir=temp_dir,
                    quiet=quiet,
                    validate_manifest=validate_manifest,
                    show_progress_bar=show_progress_bar,
                    use_s5cmd_sync=use_s5cmd_sync,
                    dirTemplate=dirTemplate,
                )

                self.assertEqual(
                    sum([len(files) for r, d, files in os.walk(temp_dir)]), 5
                )

    def test_list_indices(self):
        i = IDCClient()
        assert i.indices_overview  # assert that dict was created

    def test_discovered_indices_have_descriptions(self):
        """Test that discovered indices have descriptions from schema files."""
        i = IDCClient()
        # All indices should have descriptions
        for index_info in i.indices_overview.values():
            assert "description" in index_info
            # Most indices should have non-empty descriptions from schema files
            # (though some may be empty if the schema fetch fails)

    def test_get_index_schema(self):
        """Test that get_index_schema returns valid schema data."""
        i = IDCClient()
        # Test getting schema for the main index (always available as bundled)
        schema = i.get_index_schema("index")
        assert schema is not None
        assert "table_description" in schema
        assert "columns" in schema
        assert len(schema["columns"]) > 0

        # Test getting schema for a remote index if available
        # (may not be available if GitHub API is rate-limited)
        if "sm_index" in i.indices_overview:
            schema = i.get_index_schema("sm_index")
            assert schema is not None
            assert "table_description" in schema
            assert "columns" in schema

    def test_get_index_schema_caching(self):
        """Test that schemas are available and consistent."""
        i = IDCClient()
        # First fetch should return schema from indices_overview
        schema1 = i.get_index_schema("index")
        assert schema1 is not None
        assert "index" in i.indices_overview
        assert "schema" in i.indices_overview["index"]

        # Second fetch should return the same schema
        schema2 = i.get_index_schema("index")
        assert schema1 == schema2  # Same schema content

        # Schema should remain consistent
        schema3 = i.get_index_schema("index")
        assert schema3 is not None
        assert schema3 == schema1

    def test_get_index_schema_invalid_index(self):
        """Test that get_index_schema returns None for invalid index."""
        i = IDCClient()
        schema = i.get_index_schema("nonexistent_index")
        assert schema is None

    def test_refresh_indices_overview(self):
        """Test that refresh_indices_overview updates the indices list."""
        i = IDCClient()
        original_count = len(i.indices_overview)
        # Refresh should return updated indices
        refreshed = i.refresh_indices_overview()
        assert refreshed is not None
        assert len(refreshed) == original_count

    def test_fetch_index(self):
        i = IDCClient()
        # Check if sm_index is discovered
        assert "sm_index" in i.indices_overview
        i.fetch_index("sm_index")
        # After fetch_index, it should be installed
        assert i.indices_overview["sm_index"]["installed"] is True
        assert hasattr(i, "sm_index")

    def test_indices_urls(self):
        i = IDCClient()
        for index in i.indices_overview:
            if i.indices_overview[index]["url"] is not None:
                assert remote_file_exists(i.indices_overview[index]["url"])

    def test_clinical_index_install(self):
        i = IDCClient()
        # Check if clinical_index is discovered
        assert "clinical_index" in i.indices_overview
        i.fetch_index("clinical_index")
        # After fetch_index, it should be installed
        assert i.indices_overview["clinical_index"]["installed"] is True
        assert len(os.listdir(i.clinical_data_dir)) > 0

        nlst_canc = i.get_clinical_table("nlst_canc")
        assert nlst_canc is not None

    def test_series_files_URLs(self):
        c = IDCClient()
        seriesInstanceUID = (
            "1.3.6.1.4.1.14519.5.2.1.3671.4754.228015946741563785297552112143"
        )
        files_aws = c.get_series_file_URLs(seriesInstanceUID, "aws")
        files_gcp = c.get_series_file_URLs(seriesInstanceUID, "gcs")
        assert len(files_aws) > 0
        assert len(files_gcp) == len(files_aws)

    def test_instance_file_URLs(self):
        c = IDCClient()
        sopInstanceUID = "1.3.6.1.4.1.5962.99.1.1900325859.924065538.1719887277027.10.0"
        # UUIDs below are release-specific: this series was revised in IDC v25,
        # so both the series and instance UUIDs changed from the previous release.
        file_url = "s3://idc-open-data/5b2656ac-ad4f-45a2-810e-359c40793e7d/2a7d102f-f199-4be0-a237-9bc485f0c89a.dcm"
        files_aws = c.get_instance_file_URL(sopInstanceUID, "aws")
        files_gcp = c.get_instance_file_URL(sopInstanceUID, "gcs")
        assert files_aws == files_gcp == file_url

    def test_get_viewer_URL_with_series(self):
        """Test get_viewer_URL with a seriesInstanceUID."""
        c = IDCClient()
        # Test with a regular series
        seriesInstanceUID = (
            "1.3.6.1.4.1.14519.5.2.1.3671.4754.228015946741563785297552112143"
        )
        viewer_url = c.get_viewer_URL(seriesInstanceUID=seriesInstanceUID)
        self.assertIsNotNone(viewer_url)
        # Should use OHIF v3 by default for non-SM series
        self.assertIn("v3/viewer", viewer_url)
        self.assertIn(f"initialSeriesInstanceUID={seriesInstanceUID}", viewer_url)

    def test_get_viewer_URL_with_study(self):
        """Test get_viewer_URL with a studyInstanceUID."""
        c = IDCClient()
        studyInstanceUID = (
            "1.3.6.1.4.1.14519.5.2.1.6279.6001.175012972118199124641098335511"
        )
        viewer_url = c.get_viewer_URL(studyInstanceUID=studyInstanceUID)
        self.assertIsNotNone(viewer_url)
        self.assertIn(studyInstanceUID, viewer_url)

    def test_get_viewer_URL_with_viewer_selector(self):
        """Test get_viewer_URL with explicit viewer_selector."""
        c = IDCClient()
        seriesInstanceUID = (
            "1.3.6.1.4.1.14519.5.2.1.3671.4754.228015946741563785297552112143"
        )
        # Test with OHIF v2
        viewer_url = c.get_viewer_URL(
            seriesInstanceUID=seriesInstanceUID, viewer_selector="ohif_v2"
        )
        self.assertIn("/viewer/", viewer_url)
        self.assertNotIn("/v3/", viewer_url)

        # Test with OHIF v3
        viewer_url = c.get_viewer_URL(
            seriesInstanceUID=seriesInstanceUID, viewer_selector="ohif_v3"
        )
        self.assertIn("/v3/viewer", viewer_url)
        self.assertIn(f"initialSeriesInstanceUID={seriesInstanceUID}", viewer_url)

        # Test with Slim
        viewer_url = c.get_viewer_URL(
            seriesInstanceUID=seriesInstanceUID, viewer_selector="slim"
        )
        self.assertIn("/slim/studies/", viewer_url)

    def test_get_viewer_URL_ohif_v3_param(self):
        """Test that OHIF v3 uses initialSeriesInstanceUID instead of SeriesInstanceUIDs."""
        c = IDCClient()
        seriesInstanceUID = (
            "1.3.6.1.4.1.14519.5.2.1.3671.4754.228015946741563785297552112143"
        )
        viewer_url = c.get_viewer_URL(
            seriesInstanceUID=seriesInstanceUID, viewer_selector="ohif_v3"
        )
        # Should use initialSeriesInstanceUID, not SeriesInstanceUIDs
        self.assertIn("initialSeriesInstanceUID=", viewer_url)
        self.assertNotIn("SeriesInstanceUIDs=", viewer_url)

    def test_get_viewer_URL_derived_series_in_sm_study(self):
        """Test that derived series (e.g., SEG) in SM studies use Slim viewer.

        This tests the fix for the issue where derived series like SEG were not
        properly detected as being part of a study with SM modality.
        """
        c = IDCClient()
        # This is a SEG series in a study that also contains SM series
        seg_seriesInstanceUID = (
            "1.2.826.0.1.3680043.10.511.3.13030052368605737491286008410171774"
        )

        # Without specifying viewer_selector, it should detect SM in the study
        # and use Slim viewer
        viewer_url = c.get_viewer_URL(seriesInstanceUID=seg_seriesInstanceUID)
        self.assertIsNotNone(viewer_url)
        # Should use Slim viewer for studies with SM modality
        self.assertIn("/slim/studies/", viewer_url)

        # Verify the URL contains the SEG series
        self.assertIn(seg_seriesInstanceUID, viewer_url)


class TestInsufficientDiskSpaceException(unittest.TestCase):
    def setUp(self):
        self.client = IDCClient()

    @staticmethod
    def _create_mock_disk_usage(free_bytes=1000):
        """Create a mock disk usage object with the specified free space."""
        return type("DiskUsage", (), {"free": free_bytes})()

    def test_exception_attributes(self):
        """Test that the exception has the correct attributes."""
        exc = IDCClientInsufficientDiskSpaceError(
            disk_space_needed="10 GB",
            disk_space_available="5 GB",
        )
        assert exc.disk_space_needed == "10 GB"
        assert exc.disk_space_available == "5 GB"
        assert "10 GB" in str(exc)
        assert "5 GB" in str(exc)
        assert "Insufficient disk space" in str(exc)

    def test_exception_custom_message(self):
        """Test that a custom message can be provided."""
        custom_msg = "Custom error message"
        exc = IDCClientInsufficientDiskSpaceError(
            disk_space_needed="10 GB",
            disk_space_available="5 GB",
            message=custom_msg,
        )
        assert exc.message == custom_msg
        assert str(exc) == custom_msg

    def test_exception_raised_on_insufficient_space(self):
        """Test that exception is raised when disk space is insufficient."""
        # Mock the disk check to simulate insufficient space (1000 bytes = ~0.001 MB)
        mock_usage = self._create_mock_disk_usage(free_bytes=1000)
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("psutil.disk_usage", return_value=mock_usage):
                with pytest.raises(IDCClientInsufficientDiskSpaceError) as exc_info:
                    self.client.download_from_selection(
                        downloadDir=temp_dir,
                        seriesInstanceUID="1.3.6.1.4.1.14519.5.2.1.7695.1700.153974929648969296590126728101",
                    )
                assert "Insufficient disk space" in str(exc_info.value)

    def test_cli_handles_insufficient_space_gracefully(self):
        """Test that CLI handles the exception without crashing."""
        # Mock the disk check to simulate insufficient space (1000 bytes = ~0.001 MB)
        mock_usage = self._create_mock_disk_usage(free_bytes=1000)
        runner = CliRunner()
        with patch("psutil.disk_usage", return_value=mock_usage):
            result = runner.invoke(
                cli.download_from_selection,
                [
                    "--download-dir",
                    "/tmp",
                    "--study-instance-uid",
                    "1.3.6.1.4.1.14519.5.2.1.7695.1700.114861588187429958687900856462",
                ],
            )
            # The CLI should not crash (exit code 0) - the error is logged
            assert result.exit_code == 0
            # The exception was raised, handled, and logged (not re-raised)
            assert result.exception is None


class TestCitationsFromSelection(unittest.TestCase):
    def test_citations_from_selection_json(self):
        """Regression test for TypeError when debug-logging JSON dict citations."""
        source_doi = "10.1234/example-collection"
        client = IDCClient.__new__(IDCClient)
        client.index = pd.DataFrame(
            {"collection_id": ["example_collection"], "source_DOI": [source_doi]}
        )

        def fake_get(url, **_kwargs):
            response = MagicMock(status_code=200)
            response.json.return_value = {
                "id": urlsplit(url).path.lstrip("/"),
                "type": "dataset",
            }
            return response

        with patch("idc_index.index.requests.get", side_effect=fake_get):
            citations = client.citations_from_selection(
                collection_id="example_collection",
                citation_format=IDCClient.CITATION_FORMAT_JSON,
            )

        self.assertTrue(all(isinstance(c, dict) for c in citations))
        self.assertIn({"id": source_doi, "type": "dataset"}, citations)


if __name__ == "__main__":
    unittest.main()
