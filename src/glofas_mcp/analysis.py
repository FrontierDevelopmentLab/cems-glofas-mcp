"""Gridded hydrological analysis for NetCDF4 and GRIB2 GloFAS forecast datasets."""

from __future__ import annotations

import logging
import math
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import xarray as xr

from glofas_mcp.cache import CachedDataset
from glofas_mcp.errors import DataReadError, InvalidRequestError
from glofas_mcp.schemas import (
    BoundingBox,
    HotspotCell,
    InspectForecastResponse,
    LeadTimePointStats,
    PointForecastResponse,
    RegionalLeadTimeSummary,
    RegionSummaryResponse,
    VariableSummary,
)

logger = logging.getLogger("glofas_mcp.analysis")

LAT_CANDIDATES = ("latitude", "lat", "y")
LON_CANDIDATES = ("longitude", "lon", "x")
MEMBER_CANDIDATES = ("number", "member", "realization", "ensemble_member")
STEP_CANDIDATES = ("step", "leadtime", "leadtime_hour", "forecast_period")
TIME_CANDIDATES = ("valid_time", "time", "forecast_reference_time")

VARIABLE_ALIASES: dict[str, tuple[str, ...]] = {
    "river_discharge_in_the_last_24_hours": (
        "dis24",
        "dis",
        "river_discharge",
        "river_discharge_in_the_last_24_hours",
        "average_river_discharge_in_the_last_24_hours",
        "river_discharge_in_the_river_channel",
    ),
    "average_river_discharge_in_the_last_24_hours": (
        "dis24",
        "dis",
        "river_discharge",
        "average_river_discharge_in_the_last_24_hours",
        "river_discharge_in_the_last_24_hours",
    ),
    "river_discharge_in_the_river_channel": (
        "dis24",
        "dis",
        "river_discharge_in_the_river_channel",
        "river_discharge_in_the_last_24_hours",
    ),
    "soil_wetness_index": ("swir", "swi", "soil_wetness_index", "soil_wetness_index_root_zone"),
    "soil_wetness_index_root_zone": (
        "swir",
        "swi",
        "soil_wetness_index_root_zone",
        "soil_wetness_index",
    ),
    "snow_depth_water_equivalent": (
        "sd",
        "swe",
        "snow_depth_water_equivalent",
        "snow_water_equivalent",
    ),
    "snow_water_equivalent": (
        "sd",
        "swe",
        "snow_water_equivalent",
        "snow_depth_water_equivalent",
    ),
    "runoff_water_equivalent": ("rowe", "ro", "runoff_water_equivalent"),
}


@dataclass
class NormalizedForecast:
    """In-memory normalized xarray dataset with canonical coordinate names."""

    ds: xr.Dataset
    init_times: list[str]
    valid_times: list[str | None]
    leadtime_hours: list[float | None]
    has_member_dim: bool
    control_member_value: int | None


def _clean_float(value: Any) -> float | None:
    """Convert numpy/python scalar to finite float or None."""
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return round(f, 6)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in kilometres between two WGS84 points."""
    r = 6371.0088
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    )
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _format_timestamp(val: Any) -> str | None:
    """Format numpy datetime64 or datetime-like value as ISO-8601 string."""
    if val is None:
        return None
    if isinstance(val, np.datetime64):
        if np.isnat(val):
            return None
        return str(np.datetime_as_string(val, unit="s")) + "Z"
    return str(val)


def _timedelta_to_hours(val: Any) -> float | None:
    """Convert numpy timedelta64 or numeric step value to hours."""
    if val is None:
        return None
    if isinstance(val, np.timedelta64):
        if np.isnat(val):
            return None
        return float(val / np.timedelta64(1, "h"))
    if hasattr(val, "total_seconds"):
        return float(val.total_seconds()) / 3600.0
    return _clean_float(val)


def _open_single_file(path: Path) -> list[xr.Dataset]:
    """Open one NetCDF or GRIB2 file into one or more xarray Datasets."""
    suffix = path.suffix.lower()
    if suffix in (".nc", ".nc4"):
        last_err: Exception | None = None
        for engine in ("netcdf4", "h5netcdf", None):
            try:
                ds = xr.open_dataset(path, engine=engine)
                return [ds.load()]
            except Exception as exc:
                last_err = exc
        raise DataReadError(f"Failed to open NetCDF file {path.name}: {last_err}")

    if suffix in (".grib", ".grib2", ".grb", ".grb2"):
        try:
            import cfgrib

            datasets = cfgrib.open_datasets(
                str(path),
                backend_kwargs={"indexpath": ""},
            )
            if not datasets:
                raise DataReadError(f"No readable GRIB fields found in {path.name}.")
            return [ds.load() for ds in datasets]
        except DataReadError:
            raise
        except Exception as exc:
            raise DataReadError(f"Failed to open GRIB file {path.name}: {exc}") from exc

    raise DataReadError(f"Unsupported file format for {path.name}.")


def _find_dim_or_coord(ds: xr.Dataset, candidates: tuple[str, ...]) -> str | None:
    for name in candidates:
        if name in ds.dims:
            return name
    for name in candidates:
        if name in ds.coords:
            return name
    return None


def _prepare_subdataset(ds: xr.Dataset) -> xr.Dataset:
    """Normalize a single opened xarray dataset before merging."""
    ds = ds.copy()
    rename_map: dict[str, str] = {}

    lat_name = _find_dim_or_coord(ds, LAT_CANDIDATES)
    lon_name = _find_dim_or_coord(ds, LON_CANDIDATES)
    if lat_name and lat_name != "lat":
        rename_map[lat_name] = "lat"
    if lon_name and lon_name != "lon":
        rename_map[lon_name] = "lon"

    member_dim: str | None = None
    for cand in MEMBER_CANDIDATES:
        if cand in ds.dims:
            member_dim = cand
            break

    if member_dim and member_dim != "member":
        rename_map[member_dim] = "member"

    if rename_map:
        ds = ds.rename(rename_map)

    # Promote scalar 'number' coordinate (common in cfgrib control_forecast hypercubes)
    if "member" not in ds.dims:
        for cand in MEMBER_CANDIDATES:
            if cand in ds.coords and ds.coords[cand].ndim == 0:
                val = int(ds.coords[cand].item())
                ds = ds.drop_vars(cand).expand_dims(member=[val])
                break

    # Drop scalar auxiliary GRIB coords that conflict across cf/pf merges (e.g. surface)
    for var_name in list(ds.data_vars):
        data_type = ds[var_name].attrs.get("GRIB_dataType")
        if "member" not in ds.dims and data_type == "cf":
            ds = ds.expand_dims(member=[0])
            break

    return ds


def _combine_datasets(raw_datasets: list[xr.Dataset]) -> xr.Dataset:
    """Combine multiple sub-datasets (e.g. cf + pf hypercubes or zipped files)."""
    prepared = [_prepare_subdataset(ds) for ds in raw_datasets]
    if len(prepared) == 1:
        return prepared[0]

    # Separate datasets that share variables along the member dimension
    has_member = [ds for ds in prepared if "member" in ds.dims]
    no_member = [ds for ds in prepared if "member" not in ds.dims]

    # When member and non-member datasets share vars, treat non-member as control (0)
    if has_member and no_member:
        member_vars = set().union(*(set(ds.data_vars) for ds in has_member))
        promoted: list[xr.Dataset] = []
        remaining_no_member: list[xr.Dataset] = []
        for ds in no_member:
            if set(ds.data_vars) & member_vars:
                existing_members: set[int] = set()
                for mds in has_member:
                    existing_members.update(int(x) for x in mds["member"].values)
                ctrl_id = 0 if 0 not in existing_members else min(existing_members) - 1
                promoted.append(ds.expand_dims(member=[ctrl_id]))
            else:
                remaining_no_member.append(ds)
        has_member.extend(promoted)
        no_member = remaining_no_member

    merged_parts: list[xr.Dataset] = []
    if has_member:
        # Group by identical variable sets so cf + pf concat cleanly along member
        by_varset: dict[frozenset[str], list[xr.Dataset]] = {}
        for ds in has_member:
            key = frozenset(str(v) for v in ds.data_vars)
            by_varset.setdefault(key, []).append(ds)
        for group in by_varset.values():
            if len(group) == 1:
                merged_parts.append(group[0])
            else:
                combined = xr.concat(
                    group,
                    dim="member",
                    coords="minimal",
                    compat="override",
                    combine_attrs="override",
                )
                combined = combined.sortby("member")
                merged_parts.append(combined)

    merged_parts.extend(no_member)
    if len(merged_parts) == 1:
        return merged_parts[0]
    return xr.merge(merged_parts, compat="override", combine_attrs="override")


def load_normalized_forecast(cached: CachedDataset) -> NormalizedForecast:
    """Load and normalize all files belonging to a cached GloFAS forecast."""
    raw_datasets: list[xr.Dataset] = []
    for file_path in cached.files:
        raw_datasets.extend(_open_single_file(file_path))

    if not raw_datasets:
        raise DataReadError(f"Cached dataset '{cached.dataset_id}' contains no readable data.")

    ds = _combine_datasets(raw_datasets)

    if "lat" not in ds.dims or "lon" not in ds.dims:
        raise DataReadError(
            f"Dataset '{cached.dataset_id}' is missing latitude/longitude dimensions "
            f"(found dims: {list(ds.dims)})."
        )

    # Extract init_times if forecast reference time is present
    init_times: list[str] = []
    init_time_dt: np.datetime64 | None = None
    for ref_cand in ("forecast_reference_time", "time"):
        if ref_cand in ds.coords:
            coord = ds.coords[ref_cand]
            # Only treat `time` as init_time if there is also a step/leadtime dimension
            has_step = any(s in ds.dims for s in STEP_CANDIDATES)
            if ref_cand == "forecast_reference_time" or has_step:
                vals = np.atleast_1d(coord.values)
                for v in vals:
                    ts = _format_timestamp(v)
                    if ts:
                        init_times.append(ts)
                if len(vals) > 0 and isinstance(vals[0], np.datetime64):
                    init_time_dt = vals[0]
                if ref_cand in ds.dims and ds.sizes[ref_cand] == 1:
                    ds = ds.isel({ref_cand: 0})
                break

    # Identify the forecast time/step axis and rename it to `leadtime`
    step_dim = next((c for c in STEP_CANDIDATES if c in ds.dims), None)
    time_dim = next((c for c in TIME_CANDIDATES if c in ds.dims), None)

    leadtime_hours: list[float | None] = []
    valid_times: list[str | None] = []

    if step_dim is not None:
        if step_dim != "leadtime":
            ds = ds.rename({step_dim: "leadtime"})
        step_vals = ds.coords["leadtime"].values
        leadtime_hours = [_timedelta_to_hours(v) for v in step_vals]
        if "valid_time" in ds.coords and ds.coords["valid_time"].ndim >= 1:
            vt_vals = np.atleast_1d(ds.coords["valid_time"].values).ravel()
            valid_times = [_format_timestamp(v) for v in vt_vals[: len(leadtime_hours)]]
        elif init_time_dt is not None:
            for hr in leadtime_hours:
                if hr is not None:
                    vt = init_time_dt + np.timedelta64(int(round(hr * 3600)), "s")
                    valid_times.append(_format_timestamp(vt))
                else:
                    valid_times.append(None)
        else:
            valid_times = [None] * len(leadtime_hours)
    elif time_dim is not None:
        if time_dim != "leadtime":
            ds = ds.rename({time_dim: "leadtime"})
        t_vals = ds.coords["leadtime"].values
        valid_times = [_format_timestamp(v) for v in t_vals]
        if init_time_dt is not None:
            for v in t_vals:
                if isinstance(v, np.datetime64):
                    leadtime_hours.append(_timedelta_to_hours(v - init_time_dt))
                else:
                    leadtime_hours.append(None)
        else:
            leadtime_hours = [None] * len(valid_times)
    else:
        # Single static/snapshot field without time dimension
        ds = ds.expand_dims(leadtime=[0])
        leadtime_hours = [None]
        valid_times = [init_times[0] if init_times else None]

    has_member_dim = "member" in ds.dims
    control_member_value: int | None = None
    if has_member_dim:
        member_vals = [int(x) for x in ds.coords["member"].values]
        if 0 in member_vals:
            control_member_value = 0
        elif len(member_vals) == 1:
            control_member_value = member_vals[0]

    return NormalizedForecast(
        ds=ds,
        init_times=init_times,
        valid_times=valid_times,
        leadtime_hours=leadtime_hours,
        has_member_dim=has_member_dim,
        control_member_value=control_member_value,
    )


def resolve_variable_name(ds: xr.Dataset, requested: str | None) -> str:
    """Resolve a user/EWDS variable name to an actual xarray DataArray variable."""
    data_vars = [str(v) for v in ds.data_vars]
    if not data_vars:
        raise DataReadError("Dataset contains no data variables.")

    if not requested:
        # Prefer river discharge if present
        for candidate in VARIABLE_ALIASES["river_discharge_in_the_last_24_hours"]:
            if candidate in data_vars:
                return candidate
        return data_vars[0]

    if requested in data_vars:
        return requested

    req_lower = requested.strip().lower()
    lower_lookup = {v.lower(): v for v in data_vars}
    if req_lower in lower_lookup:
        return lower_lookup[req_lower]

    aliases = VARIABLE_ALIASES.get(req_lower, ())
    for alias in aliases:
        if alias.lower() in lower_lookup:
            return lower_lookup[alias.lower()]

    # Match against CF long_name / standard_name metadata
    for v in data_vars:
        attrs = ds[v].attrs
        for attr_key in ("long_name", "standard_name", "GRIB_name"):
            attr_val = str(attrs.get(attr_key, "")).lower()
            if req_lower in attr_val or attr_val in req_lower and attr_val:
                return v

    raise InvalidRequestError(
        f"Variable '{requested}' not found in dataset.",
        hint=f"Available variables: {', '.join(data_vars)}.",
    )


def inspect_dataset(cached: CachedDataset) -> InspectForecastResponse:
    """Produce a compact structural summary of a cached GloFAS dataset."""
    norm = load_normalized_forecast(cached)
    ds = norm.ds

    lats = ds.coords["lat"].values.astype(float)
    lons = ds.coords["lon"].values.astype(float)
    lat_range = [round(float(np.nanmin(lats)), 5), round(float(np.nanmax(lats)), 5)]
    lon_range = [round(float(np.nanmin(lons)), 5), round(float(np.nanmax(lons)), 5)]

    grid_res: list[float] | None = None
    if len(lats) >= 2 and len(lons) >= 2:
        dlat = float(np.median(np.abs(np.diff(lats))))
        dlon = float(np.median(np.abs(np.diff(lons))))
        grid_res = [round(dlat, 5), round(dlon, 5)]

    variables: list[VariableSummary] = []
    for v_name in ds.data_vars:
        da = ds[v_name]
        arr = da.values.astype(float, copy=False)
        total_elems = arr.size
        finite = arr[np.isfinite(arr)]
        nan_frac = float(1.0 - (finite.size / total_elems)) if total_elems > 0 else 1.0
        variables.append(
            VariableSummary(
                name=str(v_name),
                long_name=da.attrs.get("long_name") or da.attrs.get("GRIB_name"),
                units=da.attrs.get("units") or da.attrs.get("GRIB_units"),
                dimensions=[str(d) for d in da.dims],
                shape=[int(s) for s in da.shape],
                min=_clean_float(np.min(finite)) if finite.size else None,
                median=_clean_float(np.median(finite)) if finite.size else None,
                max=_clean_float(np.max(finite)) if finite.size else None,
                nan_fraction=round(nan_frac, 4),
            )
        )

    member_count = int(ds.sizes["member"]) if norm.has_member_dim else 1
    clean_lt = [h for h in norm.leadtime_hours if h is not None]
    clean_vt = [t for t in norm.valid_times if t is not None]

    return InspectForecastResponse(
        dataset_id=cached.dataset_id,
        data_format=cached.data_format,
        files=[p.name for p in cached.files],
        dimensions={str(k): int(v) for k, v in ds.sizes.items()},
        lat_range=lat_range,
        lon_range=lon_range,
        grid_resolution_deg=grid_res,
        init_times=norm.init_times,
        valid_times=clean_vt,
        leadtime_hours=clean_lt,
        ensemble_member_count=member_count,
        variables=variables,
    )


def _align_lon_to_grid(lon: float, grid_lons: np.ndarray) -> float:
    """Align a [-180, 180] query longitude to [0, 360] if the dataset uses 0..360."""
    if float(np.nanmax(grid_lons)) > 180.0 and lon < 0.0:
        return lon + 360.0
    if float(np.nanmin(grid_lons)) < 0.0 and lon > 180.0:
        return lon - 360.0
    return lon


def _normalize_lon_display(lon: float) -> float:
    """Normalize longitude into [-180, 180] for clean display."""
    return lon - 360.0 if lon > 180.0 else lon


def query_point_forecast(
    cached: CachedDataset,
    *,
    lat: float,
    lon: float,
    variable: str | None = None,
    snap_radius_deg: float = 0.1,
) -> PointForecastResponse:
    """Extract a forecast time series at (lat, lon) with optional river-pixel snapping."""
    if not (-90.0 <= lat <= 90.0):
        raise InvalidRequestError(f"Latitude {lat} is out of valid range [-90, 90].")
    if not (-180.0 <= lon <= 180.0):
        raise InvalidRequestError(f"Longitude {lon} is out of valid range [-180, 180].")
    if snap_radius_deg < 0.0 or snap_radius_deg > 2.0:
        raise InvalidRequestError("snap_radius_deg must be between 0.0 and 2.0 degrees.")

    norm = load_normalized_forecast(cached)
    ds = norm.ds
    var_name = resolve_variable_name(ds, variable)
    da = ds[var_name]
    units = da.attrs.get("units") or da.attrs.get("GRIB_units")

    lats = ds.coords["lat"].values.astype(float)
    lons = ds.coords["lon"].values.astype(float)
    query_lon = _align_lon_to_grid(lon, lons)

    lat_min, lat_max = float(np.min(lats)), float(np.max(lats))
    lon_min, lon_max = float(np.min(lons)), float(np.max(lons))
    margin = max(snap_radius_deg, 0.25)
    in_lat = lat_min - margin <= lat <= lat_max + margin
    in_lon = lon_min - margin <= query_lon <= lon_max + margin
    if not (in_lat and in_lon):
        raise InvalidRequestError(
            f"Point ({lat}, {lon}) is outside the cached dataset extent "
            f"(lat [{lat_min:.3f}, {lat_max:.3f}], lon [{lon_min:.3f}, {lon_max:.3f}]).",
            hint="Request a forecast covering this location via glofas_request_forecast.",
        )

    # Default nearest-neighbor indices
    nearest_lat_idx = int(np.argmin(np.abs(lats - lat)))
    nearest_lon_idx = int(np.argmin(np.abs(lons - query_lon)))

    selected_lat_idx = nearest_lat_idx
    selected_lon_idx = nearest_lon_idx
    snap_applied = False

    if snap_radius_deg > 0.0:
        lat_candidates = np.where(np.abs(lats - lat) <= snap_radius_deg)[0]
        lon_candidates = np.where(np.abs(lons - query_lon) <= snap_radius_deg)[0]
        if lat_candidates.size > 0 and lon_candidates.size > 0:
            sub = da.isel(lat=lat_candidates, lon=lon_candidates)
            # Score each candidate cell by its peak ensemble median (or peak value)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                collapsed = sub.median(dim="member", skipna=True) if "member" in sub.dims else sub
                score_da = collapsed.max(dim="leadtime", skipna=True)
            scores = score_da.transpose("lat", "lon").values.astype(float)
            if np.any(np.isfinite(scores)):
                flat_best = int(np.nanargmax(scores))
                best_r, best_c = np.unravel_index(flat_best, scores.shape)
                cand_lat_idx = int(lat_candidates[best_r])
                cand_lon_idx = int(lon_candidates[best_c])
                selected_lat_idx = cand_lat_idx
                selected_lon_idx = cand_lon_idx
                snap_applied = (
                    selected_lat_idx != nearest_lat_idx
                    or selected_lon_idx != nearest_lon_idx
                )

    selected_lat = float(lats[selected_lat_idx])
    selected_lon = _normalize_lon_display(float(lons[selected_lon_idx]))
    snap_dist_km = round(_haversine_km(lat, lon, selected_lat, selected_lon), 3)

    point_da = da.isel(lat=selected_lat_idx, lon=selected_lon_idx)

    series: list[LeadTimePointStats] = []
    n_steps = int(ds.sizes["leadtime"])
    for idx in range(n_steps):
        step_slice = point_da.isel(leadtime=idx)
        lt_hr = norm.leadtime_hours[idx] if idx < len(norm.leadtime_hours) else None
        vt = norm.valid_times[idx] if idx < len(norm.valid_times) else None

        if "member" in step_slice.dims:
            members = ds.coords["member"].values
            vals = step_slice.values.astype(float)
            finite = vals[np.isfinite(vals)]
            control_val: float | None = None
            if norm.control_member_value is not None:
                ctrl_mask = members == norm.control_member_value
                if np.any(ctrl_mask):
                    control_val = _clean_float(vals[ctrl_mask][0])

            if finite.size > 0:
                q10, q25, q50, q75, q90 = np.percentile(finite, [10, 25, 50, 75, 90])
                series.append(
                    LeadTimePointStats(
                        leadtime_hour=lt_hr,
                        valid_time=vt,
                        control=control_val,
                        mean=_clean_float(np.mean(finite)),
                        median=_clean_float(q50),
                        std=_clean_float(np.std(finite)),
                        min=_clean_float(np.min(finite)),
                        p10=_clean_float(q10),
                        p25=_clean_float(q25),
                        p75=_clean_float(q75),
                        p90=_clean_float(q90),
                        max=_clean_float(np.max(finite)),
                        member_count=int(finite.size),
                    )
                )
            else:
                series.append(
                    LeadTimePointStats(
                        leadtime_hour=lt_hr,
                        valid_time=vt,
                        control=control_val,
                        member_count=0,
                    )
                )
        else:
            val = _clean_float(step_slice.item())
            series.append(
                LeadTimePointStats(
                    leadtime_hour=lt_hr,
                    valid_time=vt,
                    control=val,
                    mean=val,
                    median=val,
                    std=0.0 if val is not None else None,
                    min=val,
                    p10=val,
                    p25=val,
                    p75=val,
                    p90=val,
                    max=val,
                    member_count=1 if val is not None else 0,
                )
            )

    return PointForecastResponse(
        dataset_id=cached.dataset_id,
        variable=var_name,
        units=units,
        requested_lat=lat,
        requested_lon=lon,
        selected_lat=round(selected_lat, 5),
        selected_lon=round(selected_lon, 5),
        snap_applied=snap_applied,
        snap_radius_deg=snap_radius_deg,
        snap_distance_km=snap_dist_km,
        series=series,
    )


def summarize_region(
    cached: CachedDataset,
    *,
    variable: str | None = None,
    area: list[float] | None = None,
    top_k: int = 10,
) -> RegionSummaryResponse:
    """Summarize spatial forecast evolution and identify top-K peak river cells."""
    if top_k < 1 or top_k > 100:
        raise InvalidRequestError("top_k must be between 1 and 100.")

    norm = load_normalized_forecast(cached)
    ds = norm.ds
    var_name = resolve_variable_name(ds, variable)
    da = ds[var_name]
    units = da.attrs.get("units") or da.attrs.get("GRIB_units")

    lats = ds.coords["lat"].values.astype(float)
    lons = ds.coords["lon"].values.astype(float)

    if area is not None:
        bbox = BoundingBox.from_list(area)
        west = _align_lon_to_grid(bbox.west, lons)
        east = _align_lon_to_grid(bbox.east, lons)
        lat_mask = (lats >= bbox.south) & (lats <= bbox.north)
        lon_mask = (lons >= west) & (lons <= east)
        if not np.any(lat_mask) or not np.any(lon_mask):
            raise InvalidRequestError(
                f"Sub-region {area} does not overlap cached dataset grid.",
                hint="Inspect dataset bounds with glofas_inspect_forecast.",
            )
        da = da.isel(lat=np.where(lat_mask)[0], lon=np.where(lon_mask)[0])
        lats = da.coords["lat"].values.astype(float)
        lons = da.coords["lon"].values.astype(float)
        evaluated_bbox = bbox.to_ewds_list()
    else:
        evaluated_bbox = [
            round(float(np.max(lats)), 5),
            round(_normalize_lon_display(float(np.min(lons))), 5),
            round(float(np.min(lats)), 5),
            round(_normalize_lon_display(float(np.max(lons))), 5),
        ]

    has_members = "member" in da.dims
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        if has_members:
            median_da = da.median(dim="member", skipna=True).transpose("leadtime", "lat", "lon")
            p90_da = da.quantile(0.90, dim="member", skipna=True).transpose(
                "leadtime", "lat", "lon"
            )
            mean_da = da.mean(dim="member", skipna=True).transpose("leadtime", "lat", "lon")
        else:
            median_da = da.transpose("leadtime", "lat", "lon")
            p90_da = median_da
            mean_da = median_da

    med_arr = median_da.values.astype(float)  # (leadtime, lat, lon)
    p90_arr = p90_da.values.astype(float)
    mean_arr = mean_da.values.astype(float)

    n_steps, n_lat, n_lon = med_arr.shape
    grid_cells_evaluated = n_lat * n_lon

    timeline: list[RegionalLeadTimeSummary] = []
    for idx in range(n_steps):
        frame = med_arr[idx]
        finite = frame[np.isfinite(frame)]
        lt_hr = norm.leadtime_hours[idx] if idx < len(norm.leadtime_hours) else None
        vt = norm.valid_times[idx] if idx < len(norm.valid_times) else None
        if finite.size > 0:
            p90_val, med_val = np.percentile(finite, [90, 50])
            timeline.append(
                RegionalLeadTimeSummary(
                    leadtime_hour=lt_hr,
                    valid_time=vt,
                    regional_max=_clean_float(np.max(finite)),
                    regional_p90=_clean_float(p90_val),
                    regional_median=_clean_float(med_val),
                )
            )
        else:
            timeline.append(RegionalLeadTimeSummary(leadtime_hour=lt_hr, valid_time=vt))

    # Peak value per (lat, lon) across all lead times
    with np.errstate(all="ignore"):
        any_valid = np.any(np.isfinite(med_arr), axis=0)
    valid_river_cells = int(np.sum(any_valid))

    hotspots: list[HotspotCell] = []
    if valid_river_cells > 0:
        safe_med = np.where(np.isfinite(med_arr), med_arr, -np.inf)
        peak_step_idx = np.argmax(safe_med, axis=0)  # (lat, lon)
        peak_vals = np.max(safe_med, axis=0)  # (lat, lon)

        valid_indices = np.argwhere(any_valid)
        cell_peaks = peak_vals[any_valid]
        order = np.argsort(-cell_peaks)[:top_k]

        for rank_idx, pos in enumerate(order, start=1):
            r, c = int(valid_indices[pos, 0]), int(valid_indices[pos, 1])
            step_i = int(peak_step_idx[r, c])
            peak_val = _clean_float(peak_vals[r, c])
            if peak_val is None:
                continue
            hotspots.append(
                HotspotCell(
                    rank=rank_idx,
                    lat=round(float(lats[r]), 5),
                    lon=round(_normalize_lon_display(float(lons[c])), 5),
                    peak_value=peak_val,
                    peak_ensemble_p90=_clean_float(p90_arr[step_i, r, c])
                    if has_members
                    else None,
                    peak_ensemble_mean=_clean_float(mean_arr[step_i, r, c])
                    if has_members
                    else None,
                    peak_leadtime_hour=norm.leadtime_hours[step_i]
                    if step_i < len(norm.leadtime_hours)
                    else None,
                    peak_valid_time=norm.valid_times[step_i]
                    if step_i < len(norm.valid_times)
                    else None,
                )
            )

    return RegionSummaryResponse(
        dataset_id=cached.dataset_id,
        variable=var_name,
        units=units,
        bbox=evaluated_bbox,
        grid_cells_evaluated=grid_cells_evaluated,
        valid_river_cells=valid_river_cells,
        timeline=timeline,
        hotspots=hotspots,
    )
