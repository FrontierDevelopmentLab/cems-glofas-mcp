"""Structured domain exceptions for glofas-mcp."""

from __future__ import annotations


class GlofasError(Exception):
    """Base exception for all glofas-mcp errors."""

    code: str = "glofas_error"

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        self.message = message
        self.hint = hint
        full_message = f"{message} Hint: {hint}" if hint else message
        super().__init__(full_message)


class CredentialsError(GlofasError):
    """Raised when EWDS/CDS API credentials are missing or malformed."""

    code = "credentials_error"


class LicenceNotAcceptedError(GlofasError):
    """Raised when the user has not accepted the dataset licence on EWDS."""

    code = "licence_not_accepted"


class InvalidRequestError(GlofasError):
    """Raised when forecast request parameters fail validation or guardrails."""

    code = "invalid_request"


class DatasetNotFoundError(GlofasError):
    """Raised when a requested cached dataset_id does not exist."""

    code = "dataset_not_found"


class DataReadError(GlofasError):
    """Raised when a downloaded NetCDF/GRIB2 file cannot be read or parsed."""

    code = "data_read_error"


class RemoteJobError(GlofasError):
    """Raised when an EWDS remote retrieval job fails or cannot be queried."""

    code = "remote_job_error"
