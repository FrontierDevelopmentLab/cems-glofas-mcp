"""Shared pytest fixtures for synthetic GloFAS NetCDF datasets and fake EWDS backends."""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import xarray as xr

from glofas_mcp.ewds_client import RemoteJobHandle, choose_preferred_format
from glofas_mcp.schemas import DatasetInfoResponse


def build_synthetic_glofas_netcdf(
    output_path: Path,
    *,
    lon_0_360: bool = False,
    include_members: bool = True,
) -> Path:
    """Create a realistic synthetic GloFAS NetCDF4 forecast file.

    Grid covers lat [48.2, 48.0] (descending, matching GloFAS) and lon [16.0, 16.2]
    at 0.05 deg spacing (5x5 grid):
      - River channel runs along lat=48.10 with peak at (48.10, 16.10).
      - Adjacent hillslope cell (48.15, 16.10) has low discharge (~5 m^3/s).
      - Bottom row (lat=48.00) is masked as NaN (ocean/no-data).
    """
    lats = np.array([48.20, 48.15, 48.10, 48.05, 48.00], dtype=np.float64)
    lons = np.array([16.00, 16.05, 16.10, 16.15, 16.20], dtype=np.float64)
    if lon_0_360:
        lons = np.where(lons < 0, lons + 360.0, lons)

    init_time = np.array(["2026-12-01T00:00:00"], dtype="datetime64[ns]")
    steps = np.array([24, 48, 72], dtype="timedelta64[h]")

    base = np.full((len(steps), len(lats), len(lons)), 5.0, dtype=np.float64)
    # River channel at lat_idx=2 (48.10)
    base[0, 2, :] = [120.0, 180.0, 250.0, 210.0, 160.0]
    base[1, 2, :] = [150.0, 240.0, 420.0, 310.0, 200.0]
    base[2, 2, :] = [130.0, 200.0, 350.0, 260.0, 180.0]
    # Secondary tributary at (48.05, 16.15)
    base[:, 3, 3] = [90.0, 140.0, 110.0]
    # Ocean/masked row at lat_idx=4 (48.00)
    base[:, 4, :] = np.nan

    if include_members:
        members = np.arange(0, 11, dtype=np.int32)  # 0 = control, 1..10 = perturbed
        multipliers = np.array(
            [1.00, 0.80, 0.85, 0.90, 0.95, 1.00, 1.05, 1.10, 1.15, 1.25, 1.40],
            dtype=np.float64,
        )
        data = base[None, None, :, :, :] * multipliers[None, :, None, None, None]
        ds = xr.Dataset(
            data_vars={
                "dis24": (
                    ("time", "number", "step", "latitude", "longitude"),
                    data,
                    {
                        "long_name": "River discharge in the last 24 hours",
                        "units": "m**3 s**-1",
                    },
                )
            },
            coords={
                "time": init_time,
                "number": members,
                "step": steps,
                "latitude": lats,
                "longitude": lons,
            },
        )
    else:
        data = base[None, :, :, :]
        ds = xr.Dataset(
            data_vars={
                "dis24": (
                    ("time", "step", "latitude", "longitude"),
                    data,
                    {
                        "long_name": "River discharge in the last 24 hours",
                        "units": "m**3 s**-1",
                    },
                )
            },
            coords={
                "time": init_time,
                "step": steps,
                "latitude": lats,
                "longitude": lons,
            },
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    ds.to_netcdf(output_path, engine="netcdf4")
    return output_path


def build_split_cf_pf_zip(output_zip: Path, tmp_dir: Path) -> Path:
    """Create a zip archive containing separate control (cf) and perturbed (pf) NetCDF files."""
    full_path = build_synthetic_glofas_netcdf(tmp_dir / "full.nc", include_members=True)
    full_ds = xr.open_dataset(full_path, engine="netcdf4").load()

    cf_ds = full_ds.sel(number=0).drop_vars("number")
    cf_ds["dis24"].attrs["GRIB_dataType"] = "cf"
    pf_ds = full_ds.sel(number=slice(1, 10))

    cf_path = tmp_dir / "control.nc"
    pf_path = tmp_dir / "perturbed.nc"
    cf_ds.to_netcdf(cf_path, engine="netcdf4")
    pf_ds.to_netcdf(pf_path, engine="netcdf4")

    with zipfile.ZipFile(output_zip, "w") as zf:
        zf.write(cf_path, arcname="control.nc")
        zf.write(pf_path, arcname="perturbed.nc")
    return output_zip


class FakeForecastBackend:
    """In-memory mock implementation of ForecastBackend for deterministic tests."""

    def __init__(
        self,
        sample_file: Path,
        *,
        available_formats: list[str] | None = None,
        polls_before_ready: int = 0,
    ) -> None:
        self._sample_file = sample_file
        self._available_formats = (
            available_formats if available_formats is not None else ["grib2", "netcdf"]
        )
        self._polls_before_ready = polls_before_ready
        self._job_counter = 0
        self._poll_counts: dict[str, int] = {}
        self.submitted_requests: list[dict[str, Any]] = []

    @property
    def dataset_id(self) -> str:
        return "cems-glofas-forecast"

    def check_authentication(self) -> dict[str, Any]:
        return {"id": "test-user", "api_url": "https://ewds.climate.copernicus.eu/api"}

    def get_dataset_info(self) -> DatasetInfoResponse:
        params = {
            "system_version": ["operational", "version_4_0"],
            "hydrological_model": ["lisflood"],
            "product_type": ["control_forecast", "ensemble_perturbed_forecasts"],
            "variable": [
                "river_discharge_in_the_last_24_hours",
                "runoff_water_equivalent",
                "snow_depth_water_equivalent",
                "soil_wetness_index",
            ],
            "leadtime_hour": ["24", "48", "72", "96", "120"],
            "data_format": list(self._available_formats),
        }
        _, pref = choose_preferred_format(params, "auto")
        return DatasetInfoResponse(
            dataset_id=self.dataset_id,
            title="River discharge and related forecasted data by GloFAS",
            description="Synthetic test metadata for cems-glofas-forecast.",
            begin_datetime="2020-01-01T00:00:00+00:00",
            end_datetime="2026-12-06T00:00:00+00:00",
            bbox=[-180.0, -60.0, 180.0, 90.0],
            parameters=params,
            preferred_data_format=pref,
            licences=["cems-glofas-licence"],
            api_url="https://ewds.climate.copernicus.eu/api",
        )

    def apply_constraints(self, selection: dict[str, Any]) -> dict[str, list[str]]:
        return {
            "year": ["2026"],
            "month": ["12"],
            "day": ["01", "02", "03", "04", "05", "06"],
            "leadtime_hour": ["24", "48", "72", "96", "120"],
        }

    def resolve_format_param(self, requested_format: str | None) -> tuple[str, str]:
        return choose_preferred_format(
            {"data_format": list(self._available_formats)}, requested_format
        )

    def submit_forecast(self, request: dict[str, Any]) -> RemoteJobHandle:
        self._job_counter += 1
        req_id = f"req-test-{self._job_counter:04d}"
        self.submitted_requests.append(dict(request))
        self._poll_counts[req_id] = 0
        return RemoteJobHandle(request_id=req_id, status="accepted")

    def poll_and_download(
        self,
        request_id: str,
        target_path: Path,
        *,
        wait_seconds: int,
        poll_interval: float,
    ) -> tuple[str, Path | None]:
        count = self._poll_counts.get(request_id, 0)
        self._poll_counts[request_id] = count + 1
        if count < self._polls_before_ready:
            return "running", None
        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self._sample_file, target_path)
        return "successful", target_path


@pytest.fixture
def sample_netcdf(tmp_path: Path) -> Path:
    return build_synthetic_glofas_netcdf(tmp_path / "sample_glofas.nc")
