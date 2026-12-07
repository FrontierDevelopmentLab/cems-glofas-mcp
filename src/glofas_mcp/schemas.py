"""Pydantic input/output schemas for glofas-mcp tools."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class DatasetInfoResponse(BaseModel):
    """Live metadata and available parameter options for cems-glofas-forecast."""

    dataset_id: str = Field(..., description="EWDS collection identifier.")
    title: str = Field(..., description="Human-readable collection title.")
    description: str = Field(..., description="Dataset description from EWDS.")
    begin_datetime: str | None = Field(
        default=None, description="ISO-8601 start of temporal coverage."
    )
    end_datetime: str | None = Field(
        default=None, description="ISO-8601 end of temporal coverage (latest forecast)."
    )
    bbox: list[float] | None = Field(
        default=None, description="Spatial extent as [west, south, east, north]."
    )
    parameters: dict[str, list[str]] = Field(
        default_factory=dict,
        description="Available request parameter names and valid option values.",
    )
    preferred_data_format: str = Field(
        ...,
        description="Default data format chosen automatically (prefers netcdf when available).",
    )
    licences: list[str] = Field(
        default_factory=list,
        description="Dataset licence identifiers required by EWDS.",
    )
    api_url: str = Field(..., description="Resolved EWDS API base URL.")


class ConstraintsResponse(BaseModel):
    """Constrained valid parameter combinations returned by EWDS."""

    dataset_id: str
    input_selection: dict[str, Any]
    valid_options: dict[str, list[str]]


class ForecastRequestResponse(BaseModel):
    """Result of submitting or reusing a cems-glofas-forecast retrieval."""

    status: Literal["ready", "pending"] = Field(
        ...,
        description=(
            "'ready' if data is downloaded and cached locally; 'pending' if queued on EWDS."
        ),
    )
    cached: bool = Field(
        ..., description="True if served directly from local disk cache."
    )
    dataset_id: str | None = Field(
        default=None,
        description="Local cache identifier to pass to inspect/query/summarize tools.",
    )
    request_id: str | None = Field(
        default=None,
        description="EWDS remote job identifier for polling via glofas_get_job_status.",
    )
    remote_status: str | None = Field(
        default=None,
        description="Latest EWDS job status ('accepted', 'running', 'successful').",
    )
    request_params: dict[str, Any] = Field(
        default_factory=dict,
        description="Normalized EWDS request payload.",
    )
    data_format: str = Field(..., description="Data format requested ('netcdf' or 'grib2').")
    file_size_bytes: int | None = Field(
        default=None, description="Total size of cached data files in bytes."
    )
    message: str = Field(..., description="Human-readable status summary and next step.")


class JobStatusResponse(BaseModel):
    """Status of an asynchronous EWDS retrieval job."""

    request_id: str
    remote_status: str
    ready: bool
    dataset_id: str | None = None
    file_size_bytes: int | None = None
    message: str


class CachedDatasetSummary(BaseModel):
    """Metadata summary for one locally cached forecast dataset."""

    dataset_id: str
    created_at: str
    data_format: str
    file_size_bytes: int
    files: list[str]
    request_params: dict[str, Any]
    request_id: str | None = None


class CachedForecastListResponse(BaseModel):
    """Listing of all locally cached GloFAS forecast datasets."""

    cache_dir: str
    count: int
    total_size_bytes: int
    datasets: list[CachedDatasetSummary]


class VariableSummary(BaseModel):
    """Compact structural and statistical summary of a gridded variable."""

    name: str
    long_name: str | None = None
    units: str | None = None
    dimensions: list[str]
    shape: list[int]
    min: float | None = None
    median: float | None = None
    max: float | None = None
    nan_fraction: float


class InspectForecastResponse(BaseModel):
    """Structural overview of a locally cached forecast dataset."""

    dataset_id: str
    data_format: str
    files: list[str]
    dimensions: dict[str, int]
    lat_range: list[float] | None = None
    lon_range: list[float] | None = None
    grid_resolution_deg: list[float] | None = None
    init_times: list[str] = Field(default_factory=list)
    valid_times: list[str] = Field(default_factory=list)
    leadtime_hours: list[float] = Field(default_factory=list)
    ensemble_member_count: int = 1
    variables: list[VariableSummary]


class LeadTimePointStats(BaseModel):
    """Per-lead-time forecast statistics at a single river/grid pixel."""

    leadtime_hour: float | None = None
    valid_time: str | None = None
    control: float | None = None
    mean: float | None = None
    median: float | None = None
    std: float | None = None
    min: float | None = None
    p10: float | None = None
    p25: float | None = None
    p75: float | None = None
    p90: float | None = None
    max: float | None = None
    member_count: int = 1


class PointForecastResponse(BaseModel):
    """Forecast time series extracted at a (lat, lon) coordinate."""

    dataset_id: str
    variable: str
    units: str | None = None
    requested_lat: float
    requested_lon: float
    selected_lat: float
    selected_lon: float
    snap_applied: bool
    snap_radius_deg: float
    snap_distance_km: float
    series: list[LeadTimePointStats]


class RegionalLeadTimeSummary(BaseModel):
    """Regional discharge/variable statistics at a single forecast lead time."""

    leadtime_hour: float | None = None
    valid_time: str | None = None
    regional_max: float | None = None
    regional_p90: float | None = None
    regional_median: float | None = None


class HotspotCell(BaseModel):
    """A high-value river pixel identified in a regional forecast summary."""

    rank: int
    lat: float
    lon: float
    peak_value: float
    peak_ensemble_p90: float | None = None
    peak_ensemble_mean: float | None = None
    peak_leadtime_hour: float | None = None
    peak_valid_time: str | None = None


class RegionSummaryResponse(BaseModel):
    """Spatial forecast summary and top-K peak river cells within a bounding box."""

    dataset_id: str
    variable: str
    units: str | None = None
    bbox: list[float] = Field(
        ..., description="Evaluated bounding box as [north, west, south, east]."
    )
    grid_cells_evaluated: int
    valid_river_cells: int
    timeline: list[RegionalLeadTimeSummary]
    hotspots: list[HotspotCell]


class BoundingBox(BaseModel):
    """Validated geographic bounding box [north, west, south, east]."""

    north: float = Field(..., ge=-90.0, le=90.0)
    west: float = Field(..., ge=-180.0, le=180.0)
    south: float = Field(..., ge=-90.0, le=90.0)
    east: float = Field(..., ge=-180.0, le=180.0)

    @field_validator("south")
    @classmethod
    def _validate_lat_order(cls, south: float, info: Any) -> float:
        north = info.data.get("north")
        if north is not None and north <= south:
            raise ValueError(
                f"Invalid bounding box: north ({north}) must be greater than south ({south})."
            )
        return south

    @field_validator("east")
    @classmethod
    def _validate_lon_order(cls, east: float, info: Any) -> float:
        west = info.data.get("west")
        if west is not None and east <= west:
            raise ValueError(
                f"Invalid bounding box: east ({east}) must be greater than west ({west})."
            )
        return east

    @classmethod
    def from_list(cls, area: list[float]) -> BoundingBox:
        """Construct a validated BoundingBox from [north, west, south, east]."""
        if len(area) != 4:
            raise ValueError(
                "area must contain exactly 4 coordinates: [north, west, south, east]."
            )
        return cls(north=area[0], west=area[1], south=area[2], east=area[3])

    @property
    def area_deg2(self) -> float:
        """Return approximate bounding-box area in square degrees."""
        return (self.north - self.south) * (self.east - self.west)

    def to_ewds_list(self) -> list[float]:
        """Return [north, west, south, east] formatted for EWDS requests."""
        return [self.north, self.west, self.south, self.east]
