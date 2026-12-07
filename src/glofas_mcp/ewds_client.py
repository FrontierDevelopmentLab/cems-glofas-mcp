"""Stdout-safe wrapper around ecmwf-datastores-client for CEMS GloFAS forecasts."""

from __future__ import annotations

import contextlib
import logging
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from glofas_mcp.config import ResolvedCredentials, Settings, resolve_credentials
from glofas_mcp.errors import (
    CredentialsError,
    InvalidRequestError,
    LicenceNotAcceptedError,
    RemoteJobError,
)
from glofas_mcp.schemas import DatasetInfoResponse

logger = logging.getLogger("glofas_mcp.ewds")

LICENCE_PORTAL_URL = "https://ewds.climate.copernicus.eu/datasets/cems-glofas-forecast"


@dataclass(frozen=True, slots=True)
class RemoteJobHandle:
    """Normalized handle representing an EWDS remote retrieval job."""

    request_id: str
    status: str


class ForecastBackend(Protocol):
    """Protocol implemented by EwdsClient and test fakes."""

    @property
    def dataset_id(self) -> str: ...

    def check_authentication(self) -> dict[str, Any]: ...

    def get_dataset_info(self) -> DatasetInfoResponse: ...

    def apply_constraints(self, selection: dict[str, Any]) -> dict[str, list[str]]: ...

    def resolve_format_param(self, requested_format: str | None) -> tuple[str, str]: ...

    def submit_forecast(self, request: dict[str, Any]) -> RemoteJobHandle: ...

    def poll_and_download(
        self,
        request_id: str,
        target_path: Path,
        *,
        wait_seconds: int,
        poll_interval: float,
    ) -> tuple[str, Path | None]: ...


def _extract_widget_values(widget: dict[str, Any]) -> list[str]:
    """Extract selectable string values from a CADS/EWDS form widget definition."""
    details = widget.get("details")
    if not isinstance(details, dict):
        return []
    raw_values = details.get("values")
    if not isinstance(raw_values, list):
        return []
    values: list[str] = []
    for item in raw_values:
        if isinstance(item, str):
            values.append(item)
        elif isinstance(item, dict):
            val = item.get("value") or item.get("id") or item.get("name")
            if val is not None:
                values.append(str(val))
        elif item is not None:
            values.append(str(item))
    return values


def parse_form_parameters(form: list[dict[str, Any]] | None) -> dict[str, list[str]]:
    """Parse selectable parameter options from an EWDS Collection.form list."""
    params: dict[str, list[str]] = {}
    if not form:
        return params
    for widget in form:
        if not isinstance(widget, dict):
            continue
        name = widget.get("name")
        if not name or not isinstance(name, str):
            continue
        values = _extract_widget_values(widget)
        if values:
            params[name] = values
    return params


def choose_preferred_format(
    parameters: dict[str, list[str]],
    requested_format: str | None = None,
) -> tuple[str, str]:
    """Select the EWDS format parameter key and value.

    Prefers NetCDF when exposed by the collection, falling back to GRIB2.
    """
    format_key = "data_format"
    options: list[str] = []
    for candidate_key in ("data_format", "format"):
        if candidate_key in parameters and parameters[candidate_key]:
            format_key = candidate_key
            options = parameters[candidate_key]
            break

    lower_map = {opt.lower(): opt for opt in options}

    def _pick_netcdf() -> str | None:
        for preferred in ("netcdf", "netcdf4", "netcdf-4", "netcdf_legacy"):
            if preferred in lower_map:
                return lower_map[preferred]
        for low, orig in lower_map.items():
            if "netcdf" in low:
                return orig
        return None

    def _pick_grib() -> str | None:
        for preferred in ("grib2", "grib"):
            if preferred in lower_map:
                return lower_map[preferred]
        for low, orig in lower_map.items():
            if "grib" in low:
                return orig
        return None

    req = (requested_format or "auto").strip().lower()
    if req in ("", "auto"):
        nc = _pick_netcdf()
        if nc is not None:
            return format_key, nc
        grib = _pick_grib()
        if grib is not None:
            return format_key, grib
        return format_key, "grib2"

    if req in lower_map:
        return format_key, lower_map[req]

    if "netcdf" in req:
        nc = _pick_netcdf()
        if nc is not None:
            return format_key, nc
        if options:
            raise InvalidRequestError(
                f"Requested format '{requested_format}' is not available in this collection.",
                hint=f"Available formats: {', '.join(options)}.",
            )
        return format_key, "netcdf"

    if "grib" in req:
        grib = _pick_grib()
        if grib is not None:
            return format_key, grib
        if options:
            raise InvalidRequestError(
                f"Requested format '{requested_format}' is not available in this collection.",
                hint=f"Available formats: {', '.join(options)}.",
            )
        return format_key, "grib2"

    if options:
        raise InvalidRequestError(
            f"Unsupported data_format '{requested_format}'.",
            hint=f"Use 'auto', 'netcdf', 'grib2', or one of: {', '.join(options)}.",
        )
    return format_key, requested_format or "grib2"


def _translate_api_error(exc: Exception, context: str) -> Exception:
    """Map ecmwf-datastores-client / requests exceptions to domain errors."""
    status_code: int | None = None
    response = getattr(exc, "response", None)
    if response is not None:
        status_code = getattr(response, "status_code", None)

    msg = str(exc)
    lower_msg = msg.lower()

    if status_code == 401 or "unauthorized" in lower_msg or "invalid key" in lower_msg:
        return CredentialsError(
            f"EWDS authentication failed during {context}: {msg}",
            hint=(
                "Verify your EWDS Personal Access Token and URL "
                "(https://ewds.climate.copernicus.eu/api) in ~/.cdsapirc."
            ),
        )

    if status_code == 403 and (
        "licen" in lower_msg or "terms" in lower_msg or "required" in lower_msg
    ):
        return LicenceNotAcceptedError(
            f"EWDS requires accepting the dataset licence before {context}: {msg}",
            hint=f"Open {LICENCE_PORTAL_URL} while signed in and accept the Terms of Use.",
        )

    if status_code == 400 or "invalid request" in lower_msg or "constraint" in lower_msg:
        return InvalidRequestError(
            f"EWDS rejected the forecast parameters during {context}: {msg}",
            hint="Call glofas_check_constraints with your partial selection to see valid options.",
        )

    return RemoteJobError(f"EWDS API error during {context}: {msg}")


class EwdsClient:
    """Lazy, stdout-safe wrapper over ``ecmwf.datastores.Client``."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or Settings()
        self._client: Any | None = None
        self._credentials: ResolvedCredentials | None = None
        self._cached_parameters: dict[str, list[str]] | None = None

    @property
    def dataset_id(self) -> str:
        return self._settings.dataset_id

    def _get_client(self) -> tuple[Any, ResolvedCredentials]:
        if self._client is None or self._credentials is None:
            creds = resolve_credentials(self._settings)
            from ecmwf.datastores import Client

            with contextlib.redirect_stdout(sys.stderr):
                self._client = Client(
                    url=creds.url,
                    key=creds.key,
                    progress=False,
                    log_callback=logger.log,
                )
            self._credentials = creds
        return self._client, self._credentials

    def check_authentication(self) -> dict[str, Any]:
        """Verify credentials against the EWDS endpoint."""
        client, creds = self._get_client()
        try:
            with contextlib.redirect_stdout(sys.stderr):
                info = client.check_authentication()
        except Exception as exc:
            raise _translate_api_error(exc, "authentication check") from exc
        result: dict[str, Any] = dict(info) if isinstance(info, dict) else {"raw": str(info)}
        result["api_url"] = creds.url
        result["credentials_source"] = creds.source
        return result

    def get_dataset_info(self) -> DatasetInfoResponse:
        """Fetch live cems-glofas-forecast collection metadata and form options."""
        client, creds = self._get_client()
        try:
            with contextlib.redirect_stdout(sys.stderr):
                collection = client.get_collection(self.dataset_id)
                form = collection.form
                constraints_all: dict[str, Any] = {}
                try:
                    constraints_all = collection.apply_constraints({})
                except Exception:
                    constraints_all = {}
        except Exception as exc:
            raise _translate_api_error(exc, "fetching dataset metadata") from exc

        parameters = parse_form_parameters(form)
        for key, val in constraints_all.items():
            if key not in parameters and isinstance(val, list) and val:
                parameters[key] = [str(v) for v in val]

        self._cached_parameters = parameters
        _, preferred_fmt = choose_preferred_format(parameters, "auto")

        raw_json = getattr(collection, "json", {}) or {}
        licences: list[str] = []
        raw_licences = raw_json.get("licences") or raw_json.get("cads:licences") or []
        if isinstance(raw_licences, list):
            for lic in raw_licences:
                if isinstance(lic, dict) and lic.get("id"):
                    licences.append(str(lic["id"]))
                elif isinstance(lic, str):
                    licences.append(lic)

        begin_dt = getattr(collection, "begin_datetime", None)
        end_dt = getattr(collection, "end_datetime", None)
        raw_bbox = getattr(collection, "bbox", None)
        bbox = [float(x) for x in raw_bbox] if raw_bbox is not None else None

        return DatasetInfoResponse(
            dataset_id=self.dataset_id,
            title=str(getattr(collection, "title", self.dataset_id)),
            description=str(getattr(collection, "description", "")),
            begin_datetime=begin_dt.isoformat() if begin_dt is not None else None,
            end_datetime=end_dt.isoformat() if end_dt is not None else None,
            bbox=bbox,
            parameters=parameters,
            preferred_data_format=preferred_fmt,
            licences=licences,
            api_url=creds.url,
        )

    def apply_constraints(self, selection: dict[str, Any]) -> dict[str, list[str]]:
        """Query EWDS for valid parameter options given a partial selection."""
        client, _ = self._get_client()
        try:
            with contextlib.redirect_stdout(sys.stderr):
                raw = client.apply_constraints(self.dataset_id, selection)
        except Exception as exc:
            raise _translate_api_error(exc, "applying constraints") from exc

        result: dict[str, list[str]] = {}
        if isinstance(raw, dict):
            for key, val in raw.items():
                if isinstance(val, list):
                    result[str(key)] = [str(item) for item in val]
                elif val is not None:
                    result[str(key)] = [str(val)]
        return result

    def resolve_format_param(self, requested_format: str | None) -> tuple[str, str]:
        """Resolve EWDS format key and value, loading collection metadata once if needed."""
        if self._cached_parameters is None:
            try:
                self.get_dataset_info()
            except Exception as exc:
                logger.warning(
                    "Could not inspect live collection form for format selection: %s",
                    exc,
                )
                self._cached_parameters = {}
        return choose_preferred_format(self._cached_parameters or {}, requested_format)

    def submit_forecast(self, request: dict[str, Any]) -> RemoteJobHandle:
        """Submit an asynchronous retrieval job to EWDS."""
        client, _ = self._get_client()
        try:
            with contextlib.redirect_stdout(sys.stderr):
                remote = client.submit(self.dataset_id, request)
                request_id = str(remote.request_id)
                status = str(remote.status)
        except Exception as exc:
            raise _translate_api_error(exc, "submitting forecast request") from exc
        return RemoteJobHandle(request_id=request_id, status=status)

    def poll_and_download(
        self,
        request_id: str,
        target_path: Path,
        *,
        wait_seconds: int,
        poll_interval: float,
    ) -> tuple[str, Path | None]:
        """Poll an EWDS job up to ``wait_seconds`` and download if successful."""
        client, _ = self._get_client()
        deadline = time.monotonic() + max(0, wait_seconds)
        try:
            with contextlib.redirect_stdout(sys.stderr):
                remote = client.get_remote(request_id)
                first_check = True
                while True:
                    if not first_check:
                        remote.update()
                    first_check = False
                    status = str(remote.status)
                    if status == "successful":
                        target_path.parent.mkdir(parents=True, exist_ok=True)
                        downloaded = Path(remote.download(str(target_path)))
                        return status, downloaded
                    if status in ("failed", "rejected", "dismissed", "deleted"):
                        # Trigger ecmwf-datastores-client rich error extraction when possible
                        try:
                            _ = remote.results_ready
                        except Exception as inner_exc:
                            raise _translate_api_error(
                                inner_exc, f"polling job {request_id}"
                            ) from inner_exc
                        raise RemoteJobError(
                            f"EWDS job {request_id} ended with terminal status '{status}'."
                        )
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return status, None
                    time.sleep(min(poll_interval, remaining))
        except (CredentialsError, LicenceNotAcceptedError, InvalidRequestError, RemoteJobError):
            raise
        except Exception as exc:
            raise _translate_api_error(exc, f"polling job {request_id}") from exc
