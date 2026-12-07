"""Tests for hydrological inspection, river-pixel snapping, and regional summarization."""

from __future__ import annotations

from pathlib import Path

import pytest

from glofas_mcp.analysis import (
    inspect_dataset,
    query_point_forecast,
    resolve_variable_name,
    summarize_region,
)
from glofas_mcp.cache import ForecastCache
from glofas_mcp.errors import InvalidRequestError
from tests.conftest import build_split_cf_pf_zip, build_synthetic_glofas_netcdf


def _store(tmp_path: Path, path: Path, dataset_id: str = "glofas_test") -> ForecastCache:
    cache = ForecastCache(tmp_path / "cache")
    cache.store_downloaded_file(
        dataset_id=dataset_id,
        downloaded_path=path,
        request_params={"variable": ["river_discharge_in_the_last_24_hours"]},
        data_format="netcdf",
    )
    return cache


def test_inspect_dataset_reports_dimensions_and_ensemble_count(
    tmp_path: Path, sample_netcdf: Path
) -> None:
    cache = _store(tmp_path, sample_netcdf)
    info = inspect_dataset(cache.require_dataset("glofas_test"))

    assert info.ensemble_member_count == 11
    assert info.leadtime_hours == [24.0, 48.0, 72.0]
    assert info.lat_range == [48.0, 48.2]
    assert info.lon_range == [16.0, 16.2]
    assert info.grid_resolution_deg == [0.05, 0.05]
    assert len(info.variables) == 1
    assert info.variables[0].name == "dis24"
    assert info.variables[0].units == "m**3 s**-1"
    assert info.variables[0].nan_fraction == pytest.approx(0.2, abs=1e-3)


def test_split_cf_and_pf_zip_merges_control_and_perturbed_members(tmp_path: Path) -> None:
    zip_path = build_split_cf_pf_zip(tmp_path / "split.zip", tmp_path / "work")
    cache = _store(tmp_path, zip_path, dataset_id="glofas_split")
    ds_info = inspect_dataset(cache.require_dataset("glofas_split"))
    assert ds_info.ensemble_member_count == 11

    pt = query_point_forecast(
        cache.require_dataset("glofas_split"),
        lat=48.10,
        lon=16.10,
        snap_radius_deg=0.0,
    )
    assert pt.series[1].control == pytest.approx(420.0)
    assert pt.series[1].member_count == 11


def test_query_point_forecast_snaps_from_hillslope_to_river_channel(
    tmp_path: Path, sample_netcdf: Path
) -> None:
    cache = _store(tmp_path, sample_netcdf)
    cached = cache.require_dataset("glofas_test")

    # Query hillslope (48.15, 16.10) with 0.1 deg snapping -> snaps to (48.10, 16.10)
    snapped = query_point_forecast(
        cached,
        lat=48.15,
        lon=16.10,
        variable="river_discharge_in_the_last_24_hours",
        snap_radius_deg=0.1,
    )
    assert snapped.snap_applied is True
    assert snapped.selected_lat == pytest.approx(48.10)
    assert snapped.selected_lon == pytest.approx(16.10)
    assert snapped.snap_distance_km > 4.0
    assert snapped.series[1].control == pytest.approx(420.0)
    assert snapped.series[1].p90 is not None and snapped.series[1].p90 > snapped.series[1].median  # type: ignore[operator]

    # Disabling snapping keeps exact hillslope pixel (~5 m^3/s)
    unsnapped = query_point_forecast(
        cached,
        lat=48.15,
        lon=16.10,
        snap_radius_deg=0.0,
    )
    assert unsnapped.snap_applied is False
    assert unsnapped.selected_lat == pytest.approx(48.15)
    assert unsnapped.series[1].control == pytest.approx(5.0)


def test_query_point_out_of_bounds_raises(tmp_path: Path, sample_netcdf: Path) -> None:
    cache = _store(tmp_path, sample_netcdf)
    with pytest.raises(InvalidRequestError, match="outside the cached dataset extent"):
        query_point_forecast(cache.require_dataset("glofas_test"), lat=10.0, lon=10.0)


def test_summarize_region_identifies_top_hotspots_and_sub_bbox(
    tmp_path: Path, sample_netcdf: Path
) -> None:
    cache = _store(tmp_path, sample_netcdf)
    summary = summarize_region(cache.require_dataset("glofas_test"), top_k=3)

    assert summary.grid_cells_evaluated == 25
    assert summary.valid_river_cells == 20
    assert len(summary.timeline) == 3
    assert summary.timeline[1].regional_max == pytest.approx(420.0)
    assert summary.hotspots[0].lat == pytest.approx(48.10)
    assert summary.hotspots[0].lon == pytest.approx(16.10)
    assert summary.hotspots[0].peak_leadtime_hour == pytest.approx(48.0)

    # Sub-bbox containing only tributary at (48.05, 16.15)
    sub = summarize_region(
        cache.require_dataset("glofas_test"),
        area=[48.06, 16.12, 48.00, 16.20],
        top_k=2,
    )
    assert sub.hotspots[0].lat == pytest.approx(48.05)
    assert sub.hotspots[0].lon == pytest.approx(16.15)
    assert sub.hotspots[0].peak_value == pytest.approx(140.0)


def test_deterministic_single_member_and_0_360_longitudes(tmp_path: Path) -> None:
    nc = build_synthetic_glofas_netcdf(
        tmp_path / "det.nc", lon_0_360=True, include_members=False
    )
    cache = _store(tmp_path, nc, dataset_id="glofas_det")
    pt = query_point_forecast(
        cache.require_dataset("glofas_det"),
        lat=48.10,
        lon=16.10,
        snap_radius_deg=0.0,
    )
    assert pt.series[0].control == pytest.approx(250.0)
    assert pt.series[0].member_count == 1


def test_grib2_file_inspection_and_point_query(tmp_path: Path) -> None:
    eccodes = pytest.importorskip("eccodes")
    import numpy as np

    grib_path = tmp_path / "synthetic.grib2"
    with grib_path.open("wb") as handle:
        for step_hr, peak in ((24, 250.0), (48, 410.0)):
            gid = eccodes.codes_grib_new_from_samples("regular_ll_sfc_grib2")
            eccodes.codes_set(gid, "Ni", 3)
            eccodes.codes_set(gid, "Nj", 3)
            eccodes.codes_set(gid, "latitudeOfFirstGridPointInDegrees", 48.20)
            eccodes.codes_set(gid, "latitudeOfLastGridPointInDegrees", 48.10)
            eccodes.codes_set(gid, "longitudeOfFirstGridPointInDegrees", 16.00)
            eccodes.codes_set(gid, "longitudeOfLastGridPointInDegrees", 16.10)
            eccodes.codes_set(gid, "iDirectionIncrementInDegrees", 0.05)
            eccodes.codes_set(gid, "jDirectionIncrementInDegrees", 0.05)
            eccodes.codes_set(gid, "dataDate", 20261201)
            eccodes.codes_set(gid, "dataTime", 0)
            eccodes.codes_set(gid, "step", step_hr)
            eccodes.codes_set_values(
                gid, np.array([10.0, 20.0, 30.0, 40.0, peak, 60.0, 70.0, 80.0, 90.0])
            )
            eccodes.codes_write(gid, handle)
            eccodes.codes_release(gid)

    cache = ForecastCache(tmp_path / "cache")
    cache.store_downloaded_file(
        dataset_id="glofas_grib",
        downloaded_path=grib_path,
        request_params={"data_format": "grib2"},
        data_format="grib2",
    )
    cached = cache.require_dataset("glofas_grib")
    assert cached.data_format == "grib2"

    info = inspect_dataset(cached)
    assert info.leadtime_hours == [24.0, 48.0]
    assert info.lat_range == [48.1, 48.2]

    # Query off-center cell (48.20, 16.05) -> snaps to peak center cell (48.15, 16.05)
    pt = query_point_forecast(cached, lat=48.20, lon=16.05, snap_radius_deg=0.1)
    assert pt.snap_applied is True
    assert pt.selected_lat == pytest.approx(48.15)
    assert pt.selected_lon == pytest.approx(16.05)
    assert [s.control for s in pt.series] == [pytest.approx(250.0), pytest.approx(410.0)]


def test_resolve_variable_name_supports_snow_depth_water_equivalent_alias() -> None:
    import numpy as np
    import xarray as xr

    ds = xr.Dataset(
        data_vars={"sd": (("lat", "lon"), np.ones((2, 2)))},
        coords={"lat": [48.1, 48.0], "lon": [16.0, 16.1]},
    )
    assert resolve_variable_name(ds, "snow_depth_water_equivalent") == "sd"
    assert resolve_variable_name(ds, "snow_water_equivalent") == "sd"

