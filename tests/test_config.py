"""Tests for configuration and EWDS/CDS credential resolution."""

from __future__ import annotations

from pathlib import Path

import pytest

from glofas_mcp.config import (
    DEFAULT_EWDS_URL,
    Settings,
    parse_rc_file,
    resolve_credentials,
)
from glofas_mcp.errors import CredentialsError


def test_parse_rc_file_handles_comments_and_quotes(tmp_path: Path) -> None:
    rc = tmp_path / ".cdsapirc"
    rc.write_text(
        "# Comment line\n"
        "url: 'https://ewds.climate.copernicus.eu/api'\n"
        "key: \"abc-123-token\"\n",
        encoding="utf-8",
    )
    url, key = parse_rc_file(rc)
    assert url == "https://ewds.climate.copernicus.eu/api"
    assert key == "abc-123-token"


def test_resolve_credentials_from_glofas_rc_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rc = tmp_path / "custom.cdsapirc"
    rc.write_text(
        "url: https://ewds.climate.copernicus.eu/api\nkey: rc-token-value\n",
        encoding="utf-8",
    )
    for var in (
        "GLOFAS_API_URL",
        "GLOFAS_API_KEY",
        "ECMWF_DATASTORES_URL",
        "ECMWF_DATASTORES_KEY",
        "CDSAPI_URL",
        "CDSAPI_KEY",
        "CDSAPI_RC",
        "ECMWF_DATASTORES_RC_FILE",
    ):
        monkeypatch.delenv(var, raising=False)

    settings = Settings(cdsapirc=rc)
    creds = resolve_credentials(settings)
    assert creds.url == "https://ewds.climate.copernicus.eu/api"
    assert creds.key == "rc-token-value"
    assert "GLOFAS_CDSAPIRC" in creds.source


def test_env_vars_override_rc_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rc = tmp_path / ".cdsapirc"
    rc.write_text(
        "url: https://cds.climate.copernicus.eu/api\nkey: old-key\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ECMWF_DATASTORES_KEY", "override-key")
    monkeypatch.delenv("ECMWF_DATASTORES_URL", raising=False)
    monkeypatch.delenv("CDSAPI_URL", raising=False)
    monkeypatch.delenv("CDSAPI_KEY", raising=False)

    settings = Settings(cdsapirc=rc, api_url=DEFAULT_EWDS_URL)
    creds = resolve_credentials(settings)
    assert creds.url == DEFAULT_EWDS_URL
    assert creds.key == "override-key"
    assert creds.source == "environment"


def test_missing_credentials_raises_actionable_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for var in (
        "GLOFAS_API_URL",
        "GLOFAS_API_KEY",
        "GLOFAS_CDSAPIRC",
        "ECMWF_DATASTORES_URL",
        "ECMWF_DATASTORES_KEY",
        "ECMWF_DATASTORES_RC_FILE",
        "CDSAPI_URL",
        "CDSAPI_KEY",
        "CDSAPI_RC",
    ):
        monkeypatch.delenv(var, raising=False)

    with pytest.raises(CredentialsError) as exc_info:
        resolve_credentials(Settings())
    assert "Missing EWDS/CDS API key" in str(exc_info.value)
