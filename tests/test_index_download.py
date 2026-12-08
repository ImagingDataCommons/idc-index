"""Tests for how IDCClient.fetch_index uses idc_index_data.fetch_index.

The download and its MD5 check are tested in idc-index-data.
"""

from __future__ import annotations

import logging
import urllib.error
from pathlib import Path

import idc_index_data
import pandas as pd
import pytest
from idc_index import IDCClient, IDCClientIndexVerificationError


@pytest.fixture(scope="module")
def client():
    return IDCClient()


@pytest.fixture
def sm_index_not_installed(client, monkeypatch):
    monkeypatch.setitem(client.indices_overview["sm_index"], "installed", False)
    monkeypatch.setitem(client.indices_overview["sm_index"], "file_path", None)
    monkeypatch.setattr(client, "sm_index", None)


def test_verification_error_is_idc_index_data_error():
    assert IDCClientIndexVerificationError is idc_index_data.IndexVerificationError


@pytest.mark.usefixtures("sm_index_not_installed")
def test_fetch_index_downloads_into_indices_data_dir(client, monkeypatch, tmp_path):
    calls = []

    def fake_fetch_index(name, data_dir=None):
        calls.append((name, data_dir))
        path = Path(tmp_path, f"{name}.parquet")
        pd.DataFrame({"SeriesInstanceUID": ["1.2.3"]}).to_parquet(path)
        return path

    monkeypatch.setattr(idc_index_data, "fetch_index", fake_fetch_index)
    client.fetch_index("sm_index")
    assert calls == [("sm_index", client.indices_data_dir)]
    assert client.indices_overview["sm_index"]["installed"] is True
    assert client.indices_overview["sm_index"]["file_path"] == str(
        tmp_path / "sm_index.parquet"
    )
    assert list(client.sm_index["SeriesInstanceUID"]) == ["1.2.3"]


@pytest.mark.usefixtures("sm_index_not_installed")
def test_fetch_index_logs_http_error(client, monkeypatch, caplog):
    def fake_fetch_index(name, **_kwargs):
        raise urllib.error.HTTPError(
            client.indices_overview[name]["url"], 404, "Not Found", None, None
        )

    monkeypatch.setattr(idc_index_data, "fetch_index", fake_fetch_index)
    with caplog.at_level(logging.ERROR):
        client.fetch_index("sm_index")
    assert "404" in caplog.text
    assert client.indices_overview["sm_index"]["installed"] is False
    assert client.sm_index is None


@pytest.mark.usefixtures("sm_index_not_installed")
def test_fetch_index_raises_verification_error(client, monkeypatch):
    def fake_fetch_index(_name, **_kwargs):
        raise idc_index_data.IndexVerificationError("MD5 mismatch")

    monkeypatch.setattr(idc_index_data, "fetch_index", fake_fetch_index)
    with pytest.raises(IDCClientIndexVerificationError):
        client.fetch_index("sm_index")
    assert client.indices_overview["sm_index"]["installed"] is False
