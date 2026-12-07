"""Tests for EWDS form parsing, format selection, and error translation."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from glofas_mcp.errors import (
    CredentialsError,
    InvalidRequestError,
    LicenceNotAcceptedError,
    RemoteJobError,
)
from glofas_mcp.ewds_client import (
    _translate_api_error,
    choose_preferred_format,
    parse_form_parameters,
)


def test_parse_form_parameters_extracts_strings_and_dicts() -> None:
    form = [
        {
            "name": "variable",
            "details": {"values": ["river_discharge_in_the_last_24_hours", "soil_wetness_index"]},
        },
        {
            "name": "data_format",
            "details": {"values": [{"value": "grib2"}, {"id": "netcdf"}]},
        },
        {"name": "area", "details": {}},
    ]
    parsed = parse_form_parameters(form)
    assert parsed["variable"] == ["river_discharge_in_the_last_24_hours", "soil_wetness_index"]
    assert parsed["data_format"] == ["grib2", "netcdf"]
    assert "area" not in parsed


def test_choose_preferred_format_prefers_netcdf_when_available() -> None:
    key, val = choose_preferred_format({"data_format": ["grib2", "netcdf-4"]}, "auto")
    assert key == "data_format"
    assert val == "netcdf-4"


def test_choose_preferred_format_falls_back_to_grib2() -> None:
    key, val = choose_preferred_format({"data_format": ["grib2"]}, "auto")
    assert key == "data_format"
    assert val == "grib2"


def test_choose_preferred_format_rejects_unavailable_explicit_format() -> None:
    with pytest.raises(InvalidRequestError):
        choose_preferred_format({"data_format": ["grib2"]}, "netcdf")


def test_translate_api_errors() -> None:
    err_401 = Exception("401 Unauthorized")
    err_401.response = SimpleNamespace(status_code=401)  # type: ignore[attr-defined]
    assert isinstance(_translate_api_error(err_401, "test"), CredentialsError)

    err_403 = Exception("403 required licence not accepted")
    err_403.response = SimpleNamespace(status_code=403)  # type: ignore[attr-defined]
    assert isinstance(_translate_api_error(err_403, "test"), LicenceNotAcceptedError)

    err_400 = Exception("400 invalid request parameter")
    err_400.response = SimpleNamespace(status_code=400)  # type: ignore[attr-defined]
    assert isinstance(_translate_api_error(err_400, "test"), InvalidRequestError)

    err_500 = Exception("500 internal server error")
    err_500.response = SimpleNamespace(status_code=500)  # type: ignore[attr-defined]
    assert isinstance(_translate_api_error(err_500, "test"), RemoteJobError)
