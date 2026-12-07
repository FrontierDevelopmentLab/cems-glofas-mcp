"""Deterministic local disk cache and manifest management for GloFAS forecasts."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from glofas_mcp.errors import DataReadError, DatasetNotFoundError

SUPPORTED_DATA_SUFFIXES = (".nc", ".nc4", ".grib", ".grib2", ".grb", ".grb2")
MANIFEST_VERSION = 1


@dataclass(frozen=True, slots=True)
class CachedDataset:
    """Internal representation of a locally cached forecast dataset."""

    dataset_id: str
    created_at: str
    data_format: str
    file_size_bytes: int
    files: list[Path]
    request_params: dict[str, Any]
    request_id: str | None = None


@dataclass(frozen=True, slots=True)
class PendingJobRecord:
    """Metadata stored locally for an in-flight EWDS retrieval job."""

    request_id: str
    dataset_id: str
    data_format: str
    request_params: dict[str, Any]
    submitted_at: str


def _canonicalize_value(value: Any) -> Any:
    """Normalize EWDS request values so equivalent requests hash identically."""
    if isinstance(value, dict):
        return {str(k): _canonicalize_value(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        items = [_canonicalize_value(v) for v in value]
        # Preserve coordinate order for area; sort unordered string lists
        return items
    if isinstance(value, float):
        return round(value, 6)
    return value


def canonical_request_hash(collection_id: str, request_params: dict[str, Any]) -> str:
    """Compute a deterministic dataset_id for an EWDS collection + request."""
    normalized: dict[str, Any] = {}
    for key in sorted(request_params.keys()):
        val = request_params[key]
        if key == "area" and isinstance(val, (list, tuple)):
            normalized[key] = [round(float(x), 6) for x in val]
        elif isinstance(val, (list, tuple)):
            normalized[key] = sorted(_canonicalize_value(v) for v in val)
        else:
            normalized[key] = _canonicalize_value(val)

    payload = {"collection_id": collection_id, "request": normalized}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()[:16]
    return f"glofas_{digest}"


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> list[Path]:
    """Extract supported scientific data files from a zip archive safely."""
    extracted: list[Path] = []
    dest_resolved = dest_dir.resolve()
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                target_path = (dest_dir / member.filename).resolve()
                if not str(target_path).startswith(str(dest_resolved) + os.sep):
                    raise DataReadError(
                        f"Refusing to extract unsafe zip path: {member.filename}"
                    )
                target_path.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r") as src, target_path.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                if target_path.suffix.lower() in SUPPORTED_DATA_SUFFIXES:
                    extracted.append(target_path)
    except zipfile.BadZipFile as exc:
        raise DataReadError(
            f"Downloaded archive {zip_path.name} is not a valid zip file: {exc}"
        ) from exc

    if not extracted:
        raise DataReadError(
            f"Zip archive {zip_path.name} did not contain any NetCDF or GRIB files."
        )
    return sorted(extracted)


def _detect_format_from_files(files: list[Path], fallback: str) -> str:
    """Infer concrete data format from extracted file extensions."""
    suffixes = {f.suffix.lower() for f in files}
    if suffixes & {".nc", ".nc4"}:
        return "netcdf"
    if suffixes & {".grib", ".grib2", ".grb", ".grb2"}:
        return "grib2"
    return fallback


class ForecastCache:
    """Local filesystem cache with atomic JSON manifest persistence."""

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir.expanduser()
        self.datasets_dir = self.cache_dir / "datasets"
        self.staging_dir = self.cache_dir / "staging"
        self.manifest_path = self.cache_dir / "manifest.json"
        self._ensure_dirs()

    def _ensure_dirs(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.datasets_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)

    def _load_manifest(self) -> dict[str, Any]:
        if not self.manifest_path.is_file():
            return {"version": MANIFEST_VERSION, "datasets": {}, "pending_jobs": {}}
        try:
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"version": MANIFEST_VERSION, "datasets": {}, "pending_jobs": {}}
        data.setdefault("version", MANIFEST_VERSION)
        data.setdefault("datasets", {})
        data.setdefault("pending_jobs", {})
        return data

    def _save_manifest(self, manifest: dict[str, Any]) -> None:
        self._ensure_dirs()
        serialized = json.dumps(manifest, indent=2, sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".manifest.", suffix=".tmp", dir=self.cache_dir
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
            os.replace(tmp_name, self.manifest_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def staging_target(self, dataset_id: str, data_format: str) -> Path:
        """Return a clean staging file path for downloading an EWDS artifact."""
        self._ensure_dirs()
        ext = ".nc" if "netcdf" in data_format.lower() else ".grib2"
        return self.staging_dir / f"{dataset_id}{ext}"

    def record_pending_job(
        self,
        *,
        request_id: str,
        dataset_id: str,
        data_format: str,
        request_params: dict[str, Any],
    ) -> PendingJobRecord:
        """Persist metadata for an asynchronous EWDS job."""
        manifest = self._load_manifest()
        record = PendingJobRecord(
            request_id=request_id,
            dataset_id=dataset_id,
            data_format=data_format,
            request_params=request_params,
            submitted_at=datetime.now(UTC).isoformat(),
        )
        manifest["pending_jobs"][request_id] = {
            "request_id": record.request_id,
            "dataset_id": record.dataset_id,
            "data_format": record.data_format,
            "request_params": record.request_params,
            "submitted_at": record.submitted_at,
        }
        self._save_manifest(manifest)
        return record

    def get_pending_job(self, request_id: str) -> PendingJobRecord | None:
        """Look up metadata for a previously submitted EWDS job."""
        manifest = self._load_manifest()
        raw = manifest["pending_jobs"].get(request_id)
        if not raw:
            return None
        return PendingJobRecord(
            request_id=raw["request_id"],
            dataset_id=raw["dataset_id"],
            data_format=raw["data_format"],
            request_params=raw["request_params"],
            submitted_at=raw["submitted_at"],
        )

    def store_downloaded_file(
        self,
        *,
        dataset_id: str,
        downloaded_path: Path,
        request_params: dict[str, Any],
        data_format: str,
        request_id: str | None = None,
    ) -> CachedDataset:
        """Move or unpack a downloaded file into the cache and update the manifest."""
        self._ensure_dirs()
        if not downloaded_path.is_file():
            raise DataReadError(f"Downloaded file not found at {downloaded_path}")

        dataset_dir = self.datasets_dir / dataset_id
        if dataset_dir.exists():
            shutil.rmtree(dataset_dir)
        dataset_dir.mkdir(parents=True, exist_ok=True)

        data_files: list[Path]
        if zipfile.is_zipfile(downloaded_path):
            data_files = _safe_extract_zip(downloaded_path, dataset_dir)
            downloaded_path.unlink(missing_ok=True)
        else:
            suffix = downloaded_path.suffix.lower()
            if suffix not in SUPPORTED_DATA_SUFFIXES:
                suffix = ".nc" if "netcdf" in data_format.lower() else ".grib2"
            dest_file = dataset_dir / f"forecast{suffix}"
            shutil.move(str(downloaded_path), str(dest_file))
            data_files = [dest_file]

        detected_format = _detect_format_from_files(data_files, data_format)
        total_size = sum(p.stat().st_size for p in data_files)
        created_at = datetime.now(UTC).isoformat()

        rel_files = [str(p.relative_to(self.cache_dir)) for p in data_files]
        manifest = self._load_manifest()
        manifest["datasets"][dataset_id] = {
            "dataset_id": dataset_id,
            "created_at": created_at,
            "data_format": detected_format,
            "file_size_bytes": total_size,
            "files": rel_files,
            "request_params": request_params,
            "request_id": request_id,
        }
        if request_id and request_id in manifest["pending_jobs"]:
            del manifest["pending_jobs"][request_id]
        self._save_manifest(manifest)

        return CachedDataset(
            dataset_id=dataset_id,
            created_at=created_at,
            data_format=detected_format,
            file_size_bytes=total_size,
            files=data_files,
            request_params=request_params,
            request_id=request_id,
        )

    def get_dataset(self, dataset_id: str) -> CachedDataset | None:
        """Retrieve a cached dataset if present and its files still exist on disk."""
        manifest = self._load_manifest()
        entry = manifest["datasets"].get(dataset_id)
        if not entry:
            return None
        files = [self.cache_dir / rel for rel in entry.get("files", [])]
        if not files or not all(p.is_file() for p in files):
            return None
        return CachedDataset(
            dataset_id=entry["dataset_id"],
            created_at=entry["created_at"],
            data_format=entry["data_format"],
            file_size_bytes=int(entry["file_size_bytes"]),
            files=files,
            request_params=entry.get("request_params", {}),
            request_id=entry.get("request_id"),
        )

    def require_dataset(self, dataset_id: str) -> CachedDataset:
        """Retrieve a cached dataset or raise DatasetNotFoundError."""
        dataset = self.get_dataset(dataset_id)
        if dataset is None:
            raise DatasetNotFoundError(
                f"Cached dataset '{dataset_id}' was not found.",
                hint="Call glofas_list_cached_forecasts to inspect available dataset_ids "
                "or glofas_request_forecast to download one.",
            )
        return dataset

    def list_datasets(self) -> list[CachedDataset]:
        """List all valid cached datasets sorted newest-first."""
        manifest = self._load_manifest()
        datasets: list[CachedDataset] = []
        for dataset_id in manifest["datasets"]:
            ds = self.get_dataset(dataset_id)
            if ds is not None:
                datasets.append(ds)
        datasets.sort(key=lambda d: d.created_at, reverse=True)
        return datasets
