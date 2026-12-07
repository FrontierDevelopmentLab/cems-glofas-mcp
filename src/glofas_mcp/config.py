"""Configuration and EWDS/CDS credential resolution for glofas-mcp."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from glofas_mcp.errors import CredentialsError

DEFAULT_EWDS_URL = "https://ewds.climate.copernicus.eu/api"
DEFAULT_DATASET_ID = "cems-glofas-forecast"


@dataclass(frozen=True, slots=True)
class ResolvedCredentials:
    """Resolved EWDS/CDS API credentials with source attribution."""

    url: str
    key: str
    source: str


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables (GLOFAS_*)."""

    model_config = SettingsConfigDict(
        env_prefix="GLOFAS_",
        env_file=None,
        extra="ignore",
    )

    dataset_id: str = Field(default=DEFAULT_DATASET_ID)
    default_api_url: str = Field(default=DEFAULT_EWDS_URL)
    cache_dir: Path = Field(default_factory=lambda: Path("~/.cache/glofas-mcp"))
    cdsapirc: Path | None = Field(default=None)
    api_url: str | None = Field(default=None)
    api_key: str | None = Field(default=None)
    default_wait_seconds: int = Field(default=30, ge=0, le=300)
    max_wait_seconds: int = Field(default=300, ge=1, le=1800)
    poll_interval_seconds: float = Field(default=3.0, ge=0.5, le=30.0)
    max_bbox_area_deg2: float = Field(default=2500.0, gt=0.0)
    max_leadtimes_per_request: int = Field(default=30, ge=1, le=100)
    log_level: str = Field(default="INFO")

    @property
    def resolved_cache_dir(self) -> Path:
        """Return expanded cache directory path."""
        return self.cache_dir.expanduser()


def parse_rc_file(path: Path) -> tuple[str | None, str | None]:
    """Parse a standard ~/.cdsapirc or ~/.ecmwfdatastoresrc file.

    Lines follow simple ``key: value`` formatting; comments (``# ...``) and
    blank lines are ignored.
    """
    url: str | None = None
    key: str | None = None
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CredentialsError(
            f"Unable to read credentials file at {path}: {exc}",
            hint="Check file permissions and Docker volume mount for ~/.cdsapirc.",
        ) from exc

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        field_name, field_value = line.split(":", 1)
        name = field_name.strip().lower()
        value = field_value.strip().strip("'\"")
        if not value:
            continue
        if name == "url":
            url = value
        elif name == "key":
            key = value

    return url, key


def _candidate_rc_paths(settings: Settings) -> list[tuple[str, Path]]:
    """Return ordered (source_label, path) candidates for RC files."""
    candidates: list[tuple[str, Path]] = []

    if settings.cdsapirc is not None:
        candidates.append(("env:GLOFAS_CDSAPIRC", settings.cdsapirc.expanduser()))

    for env_var in ("CDSAPI_RC", "ECMWF_DATASTORES_RC_FILE"):
        raw = os.environ.get(env_var)
        if raw:
            candidates.append((f"env:{env_var}", Path(raw).expanduser()))

    candidates.append(("file:~/.cdsapirc", Path("~/.cdsapirc").expanduser()))
    candidates.append(
        ("file:~/.ecmwfdatastoresrc", Path("~/.ecmwfdatastoresrc").expanduser())
    )
    return candidates


def resolve_credentials(settings: Settings | None = None) -> ResolvedCredentials:
    """Resolve EWDS/CDS API URL and key using explicit precedence.

    Precedence:
      1. Environment variables: ``GLOFAS_API_URL`` / ``ECMWF_DATASTORES_URL`` / ``CDSAPI_URL``
         and ``GLOFAS_API_KEY`` / ``ECMWF_DATASTORES_KEY`` / ``CDSAPI_KEY``.
      2. RC file specified by ``GLOFAS_CDSAPIRC``, ``CDSAPI_RC``,
         ``ECMWF_DATASTORES_RC_FILE``, then ``~/.cdsapirc``, then
         ``~/.ecmwfdatastoresrc``.
      3. URL falls back to ``settings.default_api_url`` if a key was provided via env.
    """
    cfg = settings or Settings()

    env_url = (
        cfg.api_url
        or os.environ.get("ECMWF_DATASTORES_URL")
        or os.environ.get("CDSAPI_URL")
    )
    env_key = (
        cfg.api_key
        or os.environ.get("ECMWF_DATASTORES_KEY")
        or os.environ.get("CDSAPI_KEY")
    )

    rc_url: str | None = None
    rc_key: str | None = None
    rc_source: str | None = None
    explicit_rc_checked: list[str] = []

    for label, path in _candidate_rc_paths(cfg):
        if label.startswith("env:"):
            explicit_rc_checked.append(f"{label}={path}")
            if not path.is_file():
                raise CredentialsError(
                    f"Credentials file specified by {label} does not exist: {path}",
                    hint="Ensure the file exists and is mounted into the container.",
                )
        if path.is_file():
            rc_url, rc_key = parse_rc_file(path)
            rc_source = f"{label} ({path})"
            break

    final_url = (env_url or rc_url or "").strip()
    final_key = (env_key or rc_key or "").strip()

    if final_key and not final_url:
        final_url = cfg.default_api_url

    if not final_key:
        checked = ", ".join(explicit_rc_checked) if explicit_rc_checked else "~/.cdsapirc"
        raise CredentialsError(
            f"Missing EWDS/CDS API key (checked env vars and {checked}).",
            hint=(
                "Run scripts/install.sh to configure ~/.cdsapirc with your EWDS "
                "Personal Access Token, or pass ECMWF_DATASTORES_KEY / GLOFAS_API_KEY."
            ),
        )

    if not final_url:
        raise CredentialsError(
            "Missing EWDS/CDS API URL.",
            hint=f"Set url: {DEFAULT_EWDS_URL} in ~/.cdsapirc or GLOFAS_API_URL.",
        )

    source = "environment" if env_key else rc_source or "unknown"

    return ResolvedCredentials(url=final_url, key=final_key, source=source)
