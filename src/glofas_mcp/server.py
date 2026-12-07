"""MCP server definition and tool orchestration for glofas-mcp."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import date as dt_date
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from glofas_mcp.analysis import inspect_dataset, query_point_forecast, summarize_region
from glofas_mcp.cache import ForecastCache, canonical_request_hash
from glofas_mcp.config import Settings
from glofas_mcp.errors import InvalidRequestError
from glofas_mcp.ewds_client import EwdsClient, ForecastBackend
from glofas_mcp.schemas import (
    BoundingBox,
    CachedDatasetSummary,
    CachedForecastListResponse,
    ConstraintsResponse,
    DatasetInfoResponse,
    ForecastRequestResponse,
    InspectForecastResponse,
    JobStatusResponse,
    PointForecastResponse,
    RegionSummaryResponse,
)

logger = logging.getLogger("glofas_mcp.server")

DEFAULT_VARIABLES = ["river_discharge_in_the_last_24_hours"]
DEFAULT_PRODUCT_TYPES = ["control_forecast", "ensemble_perturbed_forecasts"]
DEFAULT_LEADTIME_HOURS = [24, 48, 72, 96, 120]


def _parse_iso_date(raw_date: str) -> tuple[str, str, str]:
    """Validate YYYY-MM-DD date string and split into EWDS year, month, day strings."""
    try:
        parsed = dt_date.fromisoformat(raw_date.strip())
    except ValueError as exc:
        raise InvalidRequestError(
            f"Invalid date '{raw_date}'. Expected ISO format YYYY-MM-DD (e.g. '2026-12-01')."
        ) from exc
    return f"{parsed.year:04d}", f"{parsed.month:02d}", f"{parsed.day:02d}"


def _sanitize_job_id_for_cache(request_id: str) -> str:
    """Create a filesystem-safe fallback dataset_id from an external EWDS request_id."""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", request_id)[:16]
    return f"glofas_job_{cleaned or 'unknown'}"


class GlofasService:
    """Core service backing the 8 glofas-mcp tools."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        backend: ForecastBackend | None = None,
        cache: ForecastCache | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.backend: ForecastBackend = backend or EwdsClient(self.settings)
        self.cache = cache or ForecastCache(self.settings.resolved_cache_dir)

    def get_dataset_info(self) -> DatasetInfoResponse:
        return self.backend.get_dataset_info()

    def check_constraints(self, selection: dict[str, Any]) -> ConstraintsResponse:
        valid_options = self.backend.apply_constraints(selection)
        return ConstraintsResponse(
            dataset_id=self.backend.dataset_id,
            input_selection=selection,
            valid_options=valid_options,
        )

    def request_forecast(
        self,
        *,
        date: str,
        area: list[float] | None = None,
        leadtime_hours: list[int] | None = None,
        variables: list[str] | None = None,
        product_type: list[str] | None = None,
        system_version: str = "operational",
        hydrological_model: str = "lisflood",
        data_format: Literal["auto", "netcdf", "grib2"] = "auto",
        extra_params: dict[str, Any] | None = None,
        wait_seconds: int | None = None,
        allow_large_area: bool = False,
    ) -> ForecastRequestResponse:
        year, month, day = _parse_iso_date(date)

        bbox: BoundingBox | None = None
        if area is None:
            if not allow_large_area:
                raise InvalidRequestError(
                    "An 'area' bounding box [north, west, south, east] is required by default "
                    "to prevent accidental multi-GB global downloads.",
                    hint=(
                        "Provide area=[north, west, south, east] (e.g. [50.0, 5.0, 45.0, 15.0]), "
                        "or explicitly set allow_large_area=True."
                    ),
                )
        else:
            try:
                bbox = BoundingBox.from_list(area)
            except ValueError as exc:
                raise InvalidRequestError(str(exc)) from exc
            if not allow_large_area and bbox.area_deg2 > self.settings.max_bbox_area_deg2:
                raise InvalidRequestError(
                    f"Requested area ({bbox.area_deg2:.1f} deg^2) exceeds safety limit "
                    f"({self.settings.max_bbox_area_deg2:.1f} deg^2).",
                    hint="Use a smaller bounding box or set allow_large_area=True explicitly.",
                )

        lt_list = leadtime_hours if leadtime_hours is not None else list(DEFAULT_LEADTIME_HOURS)
        if not lt_list:
            raise InvalidRequestError("leadtime_hours must contain at least one lead time.")
        if len(lt_list) > self.settings.max_leadtimes_per_request:
            raise InvalidRequestError(
                f"Requested {len(lt_list)} lead times, exceeding limit "
                f"({self.settings.max_leadtimes_per_request})."
            )
        if any(h <= 0 for h in lt_list):
            raise InvalidRequestError("All leadtime_hours values must be positive integers.")

        var_list = variables if variables else list(DEFAULT_VARIABLES)
        prod_list = product_type if product_type else list(DEFAULT_PRODUCT_TYPES)

        fmt_key, fmt_val = self.backend.resolve_format_param(data_format)

        ewds_request: dict[str, Any] = {
            "system_version": [system_version],
            "hydrological_model": [hydrological_model],
            "product_type": list(prod_list),
            "variable": list(var_list),
            "year": [year],
            "month": [month],
            "day": [day],
            "leadtime_hour": [str(int(h)) for h in sorted(set(lt_list))],
            fmt_key: fmt_val,
        }
        if bbox is not None:
            ewds_request["area"] = bbox.to_ewds_list()
        if extra_params:
            for k, v in extra_params.items():
                ewds_request[k] = v

        dataset_id = canonical_request_hash(self.backend.dataset_id, ewds_request)
        existing = self.cache.get_dataset(dataset_id)
        if existing is not None:
            return ForecastRequestResponse(
                status="ready",
                cached=True,
                dataset_id=existing.dataset_id,
                request_id=existing.request_id,
                remote_status="successful",
                request_params=existing.request_params,
                data_format=existing.data_format,
                file_size_bytes=existing.file_size_bytes,
                message=(
                    f"Served cached forecast '{existing.dataset_id}'. "
                    "Use glofas_inspect_forecast, glofas_query_point_forecast, "
                    "or glofas_summarize_region to analyze it."
                ),
            )

        wait_s = (
            self.settings.default_wait_seconds if wait_seconds is None else wait_seconds
        )
        wait_s = max(0, min(int(wait_s), self.settings.max_wait_seconds))

        job = self.backend.submit_forecast(ewds_request)
        self.cache.record_pending_job(
            request_id=job.request_id,
            dataset_id=dataset_id,
            data_format=fmt_val,
            request_params=ewds_request,
        )

        target_path = self.cache.staging_target(dataset_id, fmt_val)
        status, downloaded = self.backend.poll_and_download(
            job.request_id,
            target_path,
            wait_seconds=wait_s,
            poll_interval=self.settings.poll_interval_seconds,
        )

        if downloaded is not None:
            stored = self.cache.store_downloaded_file(
                dataset_id=dataset_id,
                downloaded_path=downloaded,
                request_params=ewds_request,
                data_format=fmt_val,
                request_id=job.request_id,
            )
            return ForecastRequestResponse(
                status="ready",
                cached=False,
                dataset_id=stored.dataset_id,
                request_id=job.request_id,
                remote_status=status,
                request_params=stored.request_params,
                data_format=stored.data_format,
                file_size_bytes=stored.file_size_bytes,
                message=(
                    f"Downloaded and cached forecast '{stored.dataset_id}' "
                    f"({stored.file_size_bytes} bytes, format={stored.data_format})."
                ),
            )

        return ForecastRequestResponse(
            status="pending",
            cached=False,
            dataset_id=None,
            request_id=job.request_id,
            remote_status=status,
            request_params=ewds_request,
            data_format=fmt_val,
            file_size_bytes=None,
            message=(
                f"EWDS job '{job.request_id}' is currently '{status}'. "
                f"Poll it with glofas_get_job_status(request_id='{job.request_id}')."
            ),
        )

    def get_job_status(
        self,
        *,
        request_id: str,
        wait_seconds: int | None = None,
    ) -> JobStatusResponse:
        if not request_id.strip():
            raise InvalidRequestError("request_id must be a non-empty string.")

        # Check if this request_id was already completed and stored in cache
        for ds in self.cache.list_datasets():
            if ds.request_id == request_id:
                return JobStatusResponse(
                    request_id=request_id,
                    remote_status="successful",
                    ready=True,
                    dataset_id=ds.dataset_id,
                    file_size_bytes=ds.file_size_bytes,
                    message=f"Job already downloaded and cached as '{ds.dataset_id}'.",
                )

        pending = self.cache.get_pending_job(request_id)
        dataset_id = (
            pending.dataset_id if pending else _sanitize_job_id_for_cache(request_id)
        )
        data_format = pending.data_format if pending else "grib2"
        request_params = pending.request_params if pending else {"request_id": request_id}

        wait_s = (
            self.settings.default_wait_seconds if wait_seconds is None else wait_seconds
        )
        wait_s = max(0, min(int(wait_s), self.settings.max_wait_seconds))

        target_path = self.cache.staging_target(dataset_id, data_format)
        status, downloaded = self.backend.poll_and_download(
            request_id,
            target_path,
            wait_seconds=wait_s,
            poll_interval=self.settings.poll_interval_seconds,
        )

        if downloaded is not None:
            stored = self.cache.store_downloaded_file(
                dataset_id=dataset_id,
                downloaded_path=downloaded,
                request_params=request_params,
                data_format=data_format,
                request_id=request_id,
            )
            return JobStatusResponse(
                request_id=request_id,
                remote_status=status,
                ready=True,
                dataset_id=stored.dataset_id,
                file_size_bytes=stored.file_size_bytes,
                message=(
                    f"Job '{request_id}' finished and is cached as '{stored.dataset_id}' "
                    f"({stored.file_size_bytes} bytes)."
                ),
            )

        return JobStatusResponse(
            request_id=request_id,
            remote_status=status,
            ready=False,
            dataset_id=None,
            file_size_bytes=None,
            message=(
                f"Job '{request_id}' is still '{status}'. "
                "Call glofas_get_job_status again shortly."
            ),
        )

    def list_cached_forecasts(self) -> CachedForecastListResponse:
        datasets = self.cache.list_datasets()
        summaries = [
            CachedDatasetSummary(
                dataset_id=ds.dataset_id,
                created_at=ds.created_at,
                data_format=ds.data_format,
                file_size_bytes=ds.file_size_bytes,
                files=[p.name for p in ds.files],
                request_params=ds.request_params,
                request_id=ds.request_id,
            )
            for ds in datasets
        ]
        return CachedForecastListResponse(
            cache_dir=str(self.cache.cache_dir),
            count=len(summaries),
            total_size_bytes=sum(s.file_size_bytes for s in summaries),
            datasets=summaries,
        )

    def inspect_forecast(self, *, dataset_id: str) -> InspectForecastResponse:
        cached = self.cache.require_dataset(dataset_id)
        return inspect_dataset(cached)

    def query_point_forecast(
        self,
        *,
        dataset_id: str,
        lat: float,
        lon: float,
        variable: str | None = None,
        snap_radius_deg: float = 0.1,
    ) -> PointForecastResponse:
        cached = self.cache.require_dataset(dataset_id)
        return query_point_forecast(
            cached,
            lat=lat,
            lon=lon,
            variable=variable,
            snap_radius_deg=snap_radius_deg,
        )

    def summarize_region(
        self,
        *,
        dataset_id: str,
        variable: str | None = None,
        area: list[float] | None = None,
        top_k: int = 10,
    ) -> RegionSummaryResponse:
        cached = self.cache.require_dataset(dataset_id)
        return summarize_region(
            cached,
            variable=variable,
            area=area,
            top_k=top_k,
        )


def create_server(
    *,
    settings: Settings | None = None,
    backend: ForecastBackend | None = None,
    cache: ForecastCache | None = None,
) -> MCPServer:
    """Create and configure the MCPServer exposing all GloFAS tools."""
    service = GlofasService(settings=settings, backend=backend, cache=cache)
    mcp = MCPServer(
        name="glofas-mcp",
        instructions=(
            "Local MCP server for the Copernicus CEMS Global Flood Awareness System "
            "(cems-glofas-forecast). Typical workflow: "
            "1) Call glofas_get_dataset_info or glofas_check_constraints to discover latest "
            "dates and valid parameters; "
            "2) Call glofas_request_forecast with a bounding box [north, west, south, east] "
            "(and poll glofas_get_job_status if pending); "
            "3) Analyze cached datasets via glofas_inspect_forecast, "
            "glofas_query_point_forecast, or glofas_summarize_region."
        ),
    )

    @mcp.tool(
        name="glofas_get_dataset_info",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    async def glofas_get_dataset_info() -> DatasetInfoResponse:
        """Fetch live coverage, variables, and parameter options for cems-glofas-forecast."""
        return await asyncio.to_thread(service.get_dataset_info)

    @mcp.tool(
        name="glofas_check_constraints",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    async def glofas_check_constraints(
        selection: dict[str, Any],
    ) -> ConstraintsResponse:
        """Validate a partial EWDS query and return valid remaining parameter options."""
        return await asyncio.to_thread(service.check_constraints, selection)

    @mcp.tool(
        name="glofas_request_forecast",
        annotations=ToolAnnotations(read_only_hint=False, open_world_hint=True),
    )
    async def glofas_request_forecast(
        date: str,
        area: list[float] | None = None,
        leadtime_hours: list[int] | None = None,
        variables: list[str] | None = None,
        product_type: list[str] | None = None,
        system_version: str = "operational",
        hydrological_model: str = "lisflood",
        data_format: Literal["auto", "netcdf", "grib2"] = "auto",
        extra_params: dict[str, Any] | None = None,
        wait_seconds: int | None = None,
        allow_large_area: bool = False,
    ) -> ForecastRequestResponse:
        """Submit or reuse a cached cems-glofas-forecast download.

        Args:
            date: Forecast initialization date in ISO format (YYYY-MM-DD).
            area: Geographic bounding box [north, west, south, east] in degrees.
            leadtime_hours: Lead times in hours (default [24, 48, 72, 96, 120]).
            variables: EWDS variable names (default ['river_discharge_in_the_last_24_hours']).
            product_type: Forecast products (control and/or ensemble_perturbed_forecasts).
            system_version: GloFAS version (default 'operational').
            hydrological_model: Hydrological model (default 'lisflood').
            data_format: 'auto' (prefers netcdf when available, else grib2), 'netcdf', or 'grib2'.
            extra_params: Optional additional EWDS parameters (e.g. forcing, timespan).
            wait_seconds: Seconds to wait for job completion before returning pending status.
            allow_large_area: Set True only to intentionally request global or >2500 deg^2 areas.
        """
        return await asyncio.to_thread(
            service.request_forecast,
            date=date,
            area=area,
            leadtime_hours=leadtime_hours,
            variables=variables,
            product_type=product_type,
            system_version=system_version,
            hydrological_model=hydrological_model,
            data_format=data_format,
            extra_params=extra_params,
            wait_seconds=wait_seconds,
            allow_large_area=allow_large_area,
        )

    @mcp.tool(
        name="glofas_get_job_status",
        annotations=ToolAnnotations(read_only_hint=False, open_world_hint=True),
    )
    async def glofas_get_job_status(
        request_id: str,
        wait_seconds: int | None = None,
    ) -> JobStatusResponse:
        """Poll an in-flight EWDS forecast job and cache the result automatically when ready."""
        return await asyncio.to_thread(
            service.get_job_status,
            request_id=request_id,
            wait_seconds=wait_seconds,
        )

    @mcp.tool(
        name="glofas_list_cached_forecasts",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def glofas_list_cached_forecasts() -> CachedForecastListResponse:
        """List locally cached GloFAS forecast datasets available for immediate analysis."""
        return await asyncio.to_thread(service.list_cached_forecasts)

    @mcp.tool(
        name="glofas_inspect_forecast",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def glofas_inspect_forecast(dataset_id: str) -> InspectForecastResponse:
        """Inspect dimensions, bounds, lead times, ensemble count, and variable stats."""
        return await asyncio.to_thread(service.inspect_forecast, dataset_id=dataset_id)

    @mcp.tool(
        name="glofas_query_point_forecast",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def glofas_query_point_forecast(
        dataset_id: str,
        lat: float,
        lon: float,
        variable: str | None = None,
        snap_radius_deg: float = 0.1,
    ) -> PointForecastResponse:
        """Extract a forecast time series (control + ensemble quantiles) at (lat, lon).

        When snap_radius_deg > 0 (default 0.1 deg), snaps to the highest-discharge grid cell
        within the search neighborhood to avoid landing on non-river hillslope pixels.
        """
        return await asyncio.to_thread(
            service.query_point_forecast,
            dataset_id=dataset_id,
            lat=lat,
            lon=lon,
            variable=variable,
            snap_radius_deg=snap_radius_deg,
        )

    @mcp.tool(
        name="glofas_summarize_region",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def glofas_summarize_region(
        dataset_id: str,
        variable: str | None = None,
        area: list[float] | None = None,
        top_k: int = 10,
    ) -> RegionSummaryResponse:
        """Summarize regional forecast evolution and rank top-K peak river cells."""
        return await asyncio.to_thread(
            service.summarize_region,
            dataset_id=dataset_id,
            variable=variable,
            area=area,
            top_k=top_k,
        )

    return mcp
