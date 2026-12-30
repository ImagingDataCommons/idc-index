from __future__ import annotations

import os
import shutil
from importlib.metadata import PackageNotFoundError, PackagePath
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
import s5cmd
from idc_index import IDCClient, index


@pytest.fixture(autouse=True)
def _small_index_files(monkeypatch, tmp_path):
    # Exercise the actual client and executable without loading the unrelated
    # full IDC index for each test.
    index_file = tmp_path / "index.parquet"
    prior_file = tmp_path / "prior.parquet"
    pd.DataFrame(
        {
            "series_aws_url": ["s3://example/example-series"],
            "series_size_MB": [1.0],
            "collection_id": ["example"],
            "Modality": ["CT"],
        }
    ).to_parquet(index_file)
    pd.DataFrame({"SeriesInstanceUID": ["1.2.3"]}).to_parquet(prior_file)
    monkeypatch.setattr(index.idc_index_data, "IDC_INDEX_PARQUET_FILEPATH", index_file)
    monkeypatch.setattr(
        index.idc_index_data, "PRIOR_VERSIONS_INDEX_PARQUET_FILEPATH", prior_file
    )


@pytest.fixture
def bundled_s5cmd():
    executable = "s5cmd.exe" if os.name == "nt" else "s5cmd"
    return str((Path(s5cmd.__file__).parent / "bin" / executable).resolve(strict=True))


def test_prefers_bundled_s5cmd(monkeypatch, tmp_path, bundled_s5cmd):
    # Simulate a system executable shadowing the environment's one, as in Slicer.
    shadowed = tmp_path / Path(bundled_s5cmd).name
    shutil.copy2(bundled_s5cmd, shadowed)
    monkeypatch.setenv("PATH", str(tmp_path))
    resolved = shutil.which("s5cmd")
    assert resolved is not None
    assert Path(resolved).resolve() == shadowed.resolve()
    assert IDCClient().s5cmdPath == bundled_s5cmd


def test_bundled_s5cmd_without_path(monkeypatch, bundled_s5cmd):
    monkeypatch.setattr(index.shutil, "which", lambda _name: None)
    assert IDCClient().s5cmdPath == bundled_s5cmd


@pytest.mark.parametrize("files", [None, []])
def test_falls_back_to_path_if_bundled_files_unavailable(
    monkeypatch, files, bundled_s5cmd
):
    monkeypatch.setattr(
        index, "distribution", lambda _name: SimpleNamespace(files=files)
    )
    monkeypatch.setattr(index.shutil, "which", lambda _name: bundled_s5cmd)
    assert IDCClient().s5cmdPath == bundled_s5cmd


def test_falls_back_to_path_if_distribution_is_missing(monkeypatch, bundled_s5cmd):
    def missing_distribution(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr(index, "distribution", missing_distribution)
    monkeypatch.setattr(index.shutil, "which", lambda _name: bundled_s5cmd)
    assert IDCClient().s5cmdPath == bundled_s5cmd


def test_falls_back_if_bundled_executable_record_is_stale(
    monkeypatch, tmp_path, bundled_s5cmd
):
    # A same-prefix auxiliary file is not the executable, and the exact binary
    # record must point to a file before it can be selected.
    binary_name = Path(bundled_s5cmd).name
    expected_record = PackagePath(f"s5cmd/bin/{binary_name}")
    auxiliary_record = PackagePath("s5cmd/bin/s5cmd-readme")
    auxiliary = tmp_path / auxiliary_record
    auxiliary.parent.mkdir(parents=True)
    auxiliary.write_text("Not an executable")
    distribution = SimpleNamespace(
        files=[auxiliary_record, expected_record],
        locate_file=lambda record: tmp_path / record,
    )
    for record in distribution.files:
        record.dist = distribution
    monkeypatch.setattr(index, "distribution", lambda _name: distribution)

    shadowed = tmp_path / "external" / binary_name
    shadowed.parent.mkdir()
    shutil.copy2(bundled_s5cmd, shadowed)
    monkeypatch.setenv("PATH", str(shadowed.parent))
    assert Path(IDCClient().s5cmdPath).resolve() == shadowed.resolve()


def test_raises_clear_error_if_no_s5cmd(monkeypatch):
    def missing_distribution(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr(index, "distribution", missing_distribution)
    monkeypatch.setattr(index.shutil, "which", lambda _name: None)
    with pytest.raises(FileNotFoundError, match="s5cmd executable not found"):
        IDCClient()
