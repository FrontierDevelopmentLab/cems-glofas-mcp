"""Tests for deterministic caching, manifest persistence, and zip extraction."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from glofas_mcp.cache import ForecastCache, canonical_request_hash
from glofas_mcp.errors import DataReadError, DatasetNotFoundError
from tests.conftest import build_split_cf_pf_zip


def test_canonical_request_hash_is_order_independent_for_lists_but_preserves_area() -> None:
    req1 = {
        "variable": ["soil_wetness_index", "river_discharge_in_the_last_24_hours"],
        "leadtime_hour": ["48", "24"],
        "area": [50.0, 5.0, 45.0, 15.0],
    }
    req2 = {
        "variable": ["river_discharge_in_the_last_24_hours", "soil_wetness_index"],
        "leadtime_hour": ["24", "48"],
        "area": [50.0, 5.0, 45.0, 15.0],
    }
    req_diff_area = {**req1, "area": [45.0, 5.0, 50.0, 15.0]}

    assert canonical_request_hash("cems-glofas-forecast", req1) == canonical_request_hash(
        "cems-glofas-forecast", req2
    )
    assert canonical_request_hash("cems-glofas-forecast", req1) != canonical_request_hash(
        "cems-glofas-forecast", req_diff_area
    )


def test_cache_stores_and_unpacks_zip_and_clears_pending_job(tmp_path: Path) -> None:
    cache = ForecastCache(tmp_path / "cache")
    zip_path = build_split_cf_pf_zip(tmp_path / "download.zip", tmp_path / "build")

    cache.record_pending_job(
        request_id="req-99",
        dataset_id="glofas_deadbeef12345678",
        data_format="netcdf",
        request_params={"year": ["2026"]},
    )
    assert cache.get_pending_job("req-99") is not None

    stored = cache.store_downloaded_file(
        dataset_id="glofas_deadbeef12345678",
        downloaded_path=zip_path,
        request_params={"year": ["2026"]},
        data_format="netcdf",
        request_id="req-99",
    )
    assert stored.data_format == "netcdf"
    assert len(stored.files) == 2
    assert cache.get_pending_job("req-99") is None
    assert len(cache.list_datasets()) == 1


def test_cache_rejects_zip_slip_archive(tmp_path: Path) -> None:
    cache = ForecastCache(tmp_path / "cache")
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../../escape.nc", b"bad")

    with pytest.raises(DataReadError, match="unsafe zip path"):
        cache.store_downloaded_file(
            dataset_id="glofas_evil",
            downloaded_path=evil_zip,
            request_params={},
            data_format="netcdf",
        )


def test_require_dataset_raises_when_missing(tmp_path: Path) -> None:
    cache = ForecastCache(tmp_path / "cache")
    with pytest.raises(DatasetNotFoundError):
        cache.require_dataset("glofas_missing")
