"""End-to-end MCP tool registration and workflow contract tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from glofas_mcp.cache import ForecastCache
from glofas_mcp.config import Settings
from glofas_mcp.errors import InvalidRequestError
from glofas_mcp.server import GlofasService, create_server
from tests.conftest import FakeForecastBackend

EXPECTED_TOOLS = {
    "glofas_get_dataset_info",
    "glofas_check_constraints",
    "glofas_request_forecast",
    "glofas_get_job_status",
    "glofas_list_cached_forecasts",
    "glofas_inspect_forecast",
    "glofas_query_point_forecast",
    "glofas_summarize_region",
}


@pytest.mark.asyncio
async def test_fastmcp_exposes_all_expected_tools(
    tmp_path: Path, sample_netcdf: Path
) -> None:
    backend = FakeForecastBackend(sample_netcdf)
    cache = ForecastCache(tmp_path / "cache")
    server = create_server(settings=Settings(), backend=backend, cache=cache)

    tools = await server.list_tools()
    tool_names = {tool.name for tool in tools}
    assert tool_names == EXPECTED_TOOLS

    # Invoke a tool through the MCPServer dispatcher and verify structured output
    call_result = await server.call_tool("glofas_get_dataset_info", {})
    assert getattr(call_result, "is_error", False) is False
    structured = getattr(call_result, "structured_content", None)
    assert structured is not None
    assert structured["dataset_id"] == "cems-glofas-forecast"
    assert structured["preferred_data_format"] == "netcdf"


def test_async_submit_poll_cache_and_analyze_workflow(
    tmp_path: Path, sample_netcdf: Path
) -> None:
    # First poll returns 'running'; second poll finishes and downloads
    backend = FakeForecastBackend(sample_netcdf, polls_before_ready=1)
    cache = ForecastCache(tmp_path / "cache")
    service = GlofasService(
        settings=Settings(default_wait_seconds=1, poll_interval_seconds=0.5),
        backend=backend,
        cache=cache,
    )

    info = service.get_dataset_info()
    assert info.preferred_data_format == "netcdf"

    constraints = service.check_constraints({"year": "2026", "month": "12"})
    assert "01" in constraints.valid_options["day"]

    # Submit forecast -> initially pending
    req_resp = service.request_forecast(
        date="2026-12-01",
        area=[48.20, 16.00, 48.00, 16.20],
        leadtime_hours=[24, 48, 72],
    )
    assert req_resp.status == "pending"
    assert req_resp.request_id is not None
    assert req_resp.data_format == "netcdf"

    # Poll job -> completes and caches
    poll_resp = service.get_job_status(request_id=req_resp.request_id)
    assert poll_resp.ready is True
    assert poll_resp.dataset_id is not None

    # Repeat identical request -> instant cache hit (no new EWDS submission)
    repeat_resp = service.request_forecast(
        date="2026-12-01",
        area=[48.20, 16.00, 48.00, 16.20],
        leadtime_hours=[24, 48, 72],
    )
    assert repeat_resp.cached is True
    assert repeat_resp.dataset_id == poll_resp.dataset_id
    assert len(backend.submitted_requests) == 1

    # List cached datasets
    listed = service.list_cached_forecasts()
    assert listed.count == 1
    assert listed.datasets[0].dataset_id == poll_resp.dataset_id

    # Inspect, point query, and summarize region
    inspected = service.inspect_forecast(dataset_id=poll_resp.dataset_id)
    assert inspected.ensemble_member_count == 11

    pt = service.query_point_forecast(
        dataset_id=poll_resp.dataset_id, lat=48.15, lon=16.10, snap_radius_deg=0.1
    )
    assert pt.snap_applied is True
    assert pt.series[1].control == pytest.approx(420.0)

    summary = service.summarize_region(dataset_id=poll_resp.dataset_id, top_k=2)
    assert summary.hotspots[0].peak_value == pytest.approx(420.0)


def test_request_forecast_guardrails_reject_missing_or_huge_area(
    tmp_path: Path, sample_netcdf: Path
) -> None:
    backend = FakeForecastBackend(sample_netcdf)
    cache = ForecastCache(tmp_path / "cache")
    service = GlofasService(settings=Settings(), backend=backend, cache=cache)

    with pytest.raises(InvalidRequestError, match="bounding box"):
        service.request_forecast(date="2026-12-01", area=None)

    with pytest.raises(InvalidRequestError, match="exceeds safety limit"):
        service.request_forecast(date="2026-12-01", area=[80.0, -100.0, -50.0, 100.0])

    # Explicit opt-in succeeds
    ok = service.request_forecast(
        date="2026-12-01",
        area=[80.0, -100.0, -50.0, 100.0],
        allow_large_area=True,
    )
    assert ok.status == "ready"


def test_request_forecast_falls_back_to_grib2_when_netcdf_unavailable(
    tmp_path: Path, sample_netcdf: Path
) -> None:
    backend = FakeForecastBackend(sample_netcdf, available_formats=["grib2"])
    cache = ForecastCache(tmp_path / "cache")
    service = GlofasService(settings=Settings(), backend=backend, cache=cache)

    resp = service.request_forecast(
        date="2026-12-01",
        area=[48.2, 16.0, 48.0, 16.2],
        leadtime_hours=[24, 48],
    )
    assert backend.submitted_requests[0]["data_format"] == "grib2"
    assert resp.status == "ready"
