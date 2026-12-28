"""Offline checks for command-line instance selection."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from click.testing import CliRunner
from idc_index import cli


def test_download_from_selection_sop_instance_uid():
    with patch.object(cli, "IDCClient") as client_class:
        result = CliRunner().invoke(
            cli.idc,
            [
                "download-from-selection",
                "--download-dir",
                ".",
                "--sop-instance-uid",
                "1.2.3, 1.2.4",
                "--sop-instance-uid",
                "1.2.5",
                "--dry-run",
                "true",
            ],
        )
        assert result.exit_code == 0, result.output
        client = client_class.return_value
        client.fetch_index.assert_called_once_with("sm_instance_index")
        client.download_from_selection.assert_called_once()
        kwargs = client.download_from_selection.call_args.kwargs
        assert kwargs["sopInstanceUID"] == ["1.2.3", "1.2.4", "1.2.5"]
        assert kwargs["dry_run"] is True


def test_download_from_selection_series_does_not_fetch_instance_index():
    with patch.object(cli, "IDCClient") as client_class:
        result = CliRunner().invoke(
            cli.download_from_selection,
            ["--download-dir", ".", "--series-instance-uid", "1.2.3"],
        )
        assert result.exit_code == 0, result.output
        client = client_class.return_value
        client.fetch_index.assert_not_called()
        kwargs = client.download_from_selection.call_args.kwargs
        assert kwargs["seriesInstanceUID"] == ["1.2.3"]
        assert kwargs.get("sopInstanceUID") is None


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--sop-instance-uid", " "], "must not be empty"),
        (["--sop-instance-uid", "1.2.3, "], "must not be empty"),
        (
            ["--sop-instance-uid", "1.2.3", "--crdc-series-uuid", "series"],
            "cannot be combined",
        ),
    ],
)
def test_download_from_selection_rejects_invalid_instance_filters(args, message):
    with patch.object(cli, "IDCClient") as client_class:
        result = CliRunner().invoke(
            cli.download_from_selection, ["--download-dir", ".", *args]
        )
        assert result.exit_code == 2
        assert message in result.output
        assert "--sop-instance-uid" in result.output
        client_class.assert_not_called()
