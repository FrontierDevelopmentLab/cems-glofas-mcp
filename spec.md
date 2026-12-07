# Specification: `glofas-mcp` — Local MCP Server for CEMS GloFAS Forecasts

## 1. Overview & Requirements

`glofas-mcp` is a local Python Model Context Protocol (MCP) server exposing forecast services from **`cems-glofas-forecast`** — the Copernicus Emergency Management Service (CEMS) **Global Flood Awareness System (GloFAS)** hosted on the Copernicus Early Warning Data Store (EWDS).

### Core Requirements
- **Python & Dockerized:** Implemented in Python (`>=3.11`) and packaged inside a self-contained Docker container bundling all Python and native geospatial dependencies (`libeccodes`, `cfgrib`, `netCDF4`, `h5netcdf`, `h5py`, `xarray`).
- **Standard `stdio` MCP Subprocess:** Exposed to MCP clients via standard `stdio` JSON-RPC (`docker run -i --rm ...`).
- **Minimal-Setup Multi-Agent Installation:** Readily installable from its GitHub repository into **Claude Code**, **Antigravity**, **Codex**, and **OpenCode** via a single installer script (`scripts/install.sh`) supporting both local Docker builds and prebuilt multi-arch GHCR images.
- **Credential Provisioning & Overrides:** Prompts the user during installation for their CDS/EWDS API URL and key and writes them to `~/.cdsapirc` (`chmod 600`), while also supporting container environment variable overrides.

---

## 2. Architecture & Technology Stack

### Dependencies
- **MCP SDK:** `mcp>=2.0.0` (`mcp.server.mcpserver.MCPServer`, `ToolAnnotations`, `stdio` transport)
- **Copernicus EWDS Client:** `ecmwf-datastores-client>=0.4.0` (live collection metadata, dynamic constraint validation, and asynchronous job submission/polling)
- **Validation & Settings:** `pydantic>=2.9.0`, `pydantic-settings>=2.6.0`
- **Hydrological Data Processing:** `xarray>=2024.10.0`, `numpy>=1.26.0`, `netCDF4>=1.7.0`, `h5netcdf>=1.3.0`, `h5py>=3.12.0`, `cfgrib>=0.9.14`, `eccodes>=2.38.0` (plus system `libeccodes0` and `libeccodes-data` in Docker)
- **Dev Tooling:** `pytest`, `pytest-asyncio`, `ruff`, `mypy`

### Module Layout

```text
.
├── spec.md                         # This specification + version changelog
├── README.md                       # Quickstart & per-agent setup guide
├── pyproject.toml                  # Package metadata, dependencies, tool config
├── Dockerfile                      # Multi-stage python:3.12-slim + libeccodes
├── .dockerignore
├── scripts/
│   └── install.sh                  # Interactive/CLI installer + agent registrar
├── src/glofas_mcp/
│   ├── __init__.py                 # Package version
│   ├── __main__.py                 # CLI entrypoint (`glofas-mcp`, `--check-auth`, `--version`)
│   ├── config.py                   # Pydantic settings + credential resolution
│   ├── errors.py                   # Structured domain exception hierarchy
│   ├── schemas.py                  # Pydantic input/output models for MCP tools
│   ├── ewds_client.py              # Stdout-safe wrapper over ecmwf-datastores-client
│   ├── cache.py                    # Deterministic disk cache + atomic manifest.json
│   ├── analysis.py                 # NetCDF4/GRIB2 loading, river snapping, ensemble stats
│   └── server.py                   # GlofasService + MCPServer tool wiring
├── tests/
│   ├── conftest.py                 # Synthetic GloFAS NetCDF/zip fixtures + fake backend
│   ├── test_config.py
│   ├── test_ewds_client.py
│   ├── test_cache.py
│   ├── test_analysis.py            # Includes NetCDF4, split CF/PF zip, and GRIB2 tests
│   ├── test_server_tools.py        # End-to-end MCPServer & workflow tests
│   └── test_stdio_e2e.py           # Subprocess stdio JSON-RPC framing smoke test
└── .github/workflows/
    ├── ci.yml                      # ruff, mypy, pytest, Docker build smoke test
    └── docker-publish.yml          # Multi-arch (amd64/arm64) publish to GHCR
```

---

## 3. Configuration, Credentials & Stdio Safety

### Credential Resolution Precedence (`config.py`)
1. **Direct environment variables:**
   - URL: `GLOFAS_API_URL` → `ECMWF_DATASTORES_URL` → `CDSAPI_URL`
   - Key: `GLOFAS_API_KEY` → `ECMWF_DATASTORES_KEY` → `CDSAPI_KEY`
2. **RC file override environment variables:** `GLOFAS_CDSAPIRC` → `CDSAPI_RC` → `ECMWF_DATASTORES_RC_FILE` (explicitly errors if set to a non-existent path)
3. **Default RC files:** `~/.cdsapirc` → `~/.ecmwfdatastoresrc`
4. **Default URL fallback:** If a key is supplied via environment without an explicit URL, defaults to `https://ewds.climate.copernicus.eu/api`.

### Runtime Settings (`GLOFAS_*`)
| Env Variable | Default | Purpose |
| :--- | :--- | :--- |
| `GLOFAS_DATASET_ID` | `cems-glofas-forecast` | Target EWDS collection ID |
| `GLOFAS_CACHE_DIR` | `~/.cache/glofas-mcp` (`/data/cache` in Docker) | Persistent cache directory |
| `GLOFAS_CDSAPIRC` | *(unset)* | Explicit RC file override |
| `GLOFAS_DEFAULT_WAIT_SECONDS` | `30` | Default bounded wait before returning `pending` |
| `GLOFAS_MAX_WAIT_SECONDS` | `300` | Upper bound for per-call job polling wait |
| `GLOFAS_POLL_INTERVAL_SECONDS` | `3.0` | Polling interval for in-flight EWDS jobs |
| `GLOFAS_MAX_BBOX_AREA_DEG2` | `2500.0` | Bounding-box area safety limit unless `allow_large_area=True` |
| `GLOFAS_MAX_LEADTIMES_PER_REQUEST` | `30` | Maximum lead-time steps per request |
| `GLOFAS_LOG_LEVEL` | `INFO` | Logging verbosity (routed strictly to `stderr`) |

### `stdio` Transport Invariants
- All Python logs (`logging.basicConfig(stream=sys.stderr, force=True)`) and `ecmwf-datastores-client` callbacks (`progress=False, log_callback=logger.log`) write exclusively to `stderr`.
- All EWDS client calls are wrapped with `contextlib.redirect_stdout(sys.stderr)` to prevent third-party prints from corrupting JSON-RPC frames.
- Docker commands must use `docker run -i --rm` (**never `-t`**). On Linux, `install.sh` passes `--user <uid>:<gid>` and absolute expanded host paths so `chmod 600 ~/.cdsapirc` is readable inside the container and cached files have host user ownership.

---

## 4. Data Formats, Caching & Hydrological Analysis

### Format Selection
- Both **NetCDF4** and **GRIB2** are supported in `analysis.py`.
- When `data_format="auto"` (default), `ewds_client.py` inspects live `cems-glofas-forecast` collection form options and **prefers NetCDF** (`netcdf`, `netcdf4`, `netcdf-4`) when exposed, automatically falling back to **`grib2`** (`grib2` / `grib`) otherwise.

### Caching & Async Job Lifecycle (`cache.py`)
- Requests are deterministically hashed (`glofas_<16-hex-sha256>`) over canonicalized collection ID and request parameters (unordered lists sorted; `area` order preserved).
- Cache metadata and in-flight `pending_jobs` are stored atomically in `<cache_dir>/manifest.json`.
- `.zip` archives returned by EWDS are safely extracted with path-traversal protection (`zip-slip` guard).
- Repeating an identical request returns an instant cache hit without contacting EWDS.

### Hydrological Analysis (`analysis.py`)
- Opens NetCDF4 (`netcdf4` → `h5netcdf`) and GRIB2 (`cfgrib.open_datasets(..., backend_kwargs={"indexpath": ""})`).
- Automatically merges split `control_forecast` (`cf`, member `0`) and `ensemble_perturbed_forecasts` (`pf`, members `1..N`) across multi-hypercube GRIB2 files or unzipped NetCDF archives.
- Resolves common EWDS long variable names (`river_discharge_in_the_last_24_hours`, `average_river_discharge_in_the_last_24_hours`, `soil_wetness_index`, `snow_depth_water_equivalent` / `snow_water_equivalent`, `runoff_water_equivalent`) to CF/GRIB short names (`dis24`, `swir`, `sd`, `rowe`).
- Supports `0..360` and `-180..180` longitudes transparently.
- **River-pixel snapping (`snap_radius_deg`):** For point queries, searches within `snap_radius_deg` (default `0.1°`) for the grid pixel with the highest peak ensemble-median value, reporting snapped coordinates and Haversine offset in kilometres so queries near cities/gauges do not silently sample dry hillslope pixels.
- Computes compact per-lead-time statistics (`control`, `mean`, `median`, `std`, `min`, `p10`, `p25`, `p75`, `p90`, `max`, `member_count`) with `NaN`/`Inf` safely serialized as `null`.

---

## 5. MCP Tool Contracts (v0.1)

| Tool | Read-Only | Open-World | Purpose |
| :--- | :---: | :---: | :--- |
| `glofas_get_dataset_info` | Yes | Yes | Fetch live temporal coverage, bbox, form parameters, preferred format, and licences from EWDS. |
| `glofas_check_constraints` | Yes | Yes | Call EWDS `apply_constraints` on a partial selection to return valid remaining options. |
| `glofas_request_forecast` | No | Yes | Validate parameters & area guardrails, reuse local cache if present, or submit to EWDS and wait up to `wait_seconds` (returning `ready` + `dataset_id` or `pending` + `request_id`). |
| `glofas_get_job_status` | No | Yes | Poll an EWDS `request_id` up to `wait_seconds`, download and cache on completion, and return `dataset_id`. |
| `glofas_list_cached_forecasts` | Yes | No | List locally cached datasets with size, files, timestamps, and original request parameters. |
| `glofas_inspect_forecast` | Yes | No | Return dimensions, lat/lon bounds, grid resolution, init/valid times, lead times, ensemble count, and per-variable stats. |
| `glofas_query_point_forecast` | Yes | No | Extract point forecast time series (`control` + ensemble quantiles) with optional river-pixel snapping. |
| `glofas_summarize_region` | Yes | No | Compute regional lead-time timeline (`max`, `p90`, `median`) and rank top-K peak river hotspot cells (optionally sliced to a sub-bbox). |

---

## 6. Containerization, Installation & CI/CD

### Docker Image (`Dockerfile`)
- Multi-stage `python:3.12-slim` image:
  - Builder stage installs `build-essential` and `libeccodes-dev`, builds a `/opt/venv` virtualenv, and installs `glofas-mcp`.
  - Runtime stage installs `ca-certificates`, `libeccodes0`, and `libeccodes-data`, creates non-root user `mcp` (UID/GID `1000`), sets world-readable permissions on `/opt/venv` for Linux `--user <uid>:<gid>` compatibility, configures `HOME=/home/mcp` and `GLOFAS_CACHE_DIR=/data/cache`, and uses `ENTRYPOINT ["glofas-mcp"]`.

### Installer (`scripts/install.sh`)
- Source repository: `https://github.com/FrontierDevelopmentLab/cems-glofas-mcp` (GHCR image: `ghcr.io/frontierdevelopmentlab/cems-glofas-mcp:latest`).
- Hybrid image acquisition: builds locally when run inside a repo clone (`--build` default), or pulls `ghcr.io/frontierdevelopmentlab/cems-glofas-mcp:latest` when run remotely (`--pull`, falling back to shallow clone + local build if no published image exists). Interactive prompts read from `/dev/tty` when stdin is piped (`curl ... | bash`).
- Prompts for API URL (default `https://ewds.climate.copernicus.eu/api`) and hidden API key; writes `~/.cdsapirc` (`chmod 600`), warning if an existing non-EWDS `~/.cdsapirc` is detected and offering `~/.ewdsapirc` as an alternative.
- Runs `docker run --rm ... <image> --check-auth` smoke test.
- Configures selected coding agents (`claude`, `antigravity`, `codex`, `opencode`, `all`, `none`) using concrete paths and Linux `--user` flags:
  - Claude Code: `claude mcp add` (or `~/.claude.json`)
  - Antigravity (App, IDE, CLI): `~/.gemini/config/mcp_config.json` (`mcpServers.glofas` with `disabled: false`, `timeoutSeconds: 600`)
  - Codex: `~/.codex/config.toml` (`[mcp_servers.glofas]`)
  - OpenCode: `~/.config/opencode/opencode.json` (`mcp.glofas`)

### CI/CD (`.github/workflows/`)
- `ci.yml`: runs `ruff check src tests`, `mypy src`, `pytest -v`, and `docker build` + `--version` check.
- `docker-publish.yml`: builds and pushes multi-arch (`linux/amd64`, `linux/arm64`) images to GHCR on `main` and `v*` tags using `GITHUB_TOKEN`.

---

## 7. Version & Change Log

### v0.1.0 (live EWDS alias alignment) — 2026-12-06
- Added `snow_depth_water_equivalent` variable alias mapping (`sd` / `swe`) in `analysis.py` to match the live EWDS `cems-glofas-forecast` schema, with unit test coverage.

### v0.1.0 (Antigravity config compliance fix) — 2026-12-06
- Updated `scripts/install.sh`, `README.md`, and `spec.md` to write Antigravity's global MCP config to `~/.gemini/config/mcp_config.json` (instead of `~/.gemini/antigravity/mcp_config.json`) and include `"disabled": false` and `"timeoutSeconds": 600` per Antigravity's MCP specification.

### v0.1.0 (repo metadata update) — 2026-12-06
- Configured canonical GitHub repository references (`FrontierDevelopmentLab/cems-glofas-mcp` / `ghcr.io/frontierdevelopmentlab/cems-glofas-mcp:latest`) across `README.md`, `scripts/install.sh`, `Dockerfile` (`org.opencontainers.image.source`), `pyproject.toml` (`[project.urls]`), and `spec.md`.
- Made `scripts/install.sh` interactive prompts `/dev/tty`-safe when invoked via piped `curl ... | bash` while preserving fork `origin` auto-detection in local clones.

### v0.1.0 — 2026-12-06
- Initial implementation of `glofas-mcp` exposing `cems-glofas-forecast` over MCP `stdio` using `mcp>=2.0.0` (`MCPServer`) and `ecmwf-datastores-client`.
- Implemented all 8 v0.1 tools: `glofas_get_dataset_info`, `glofas_check_constraints`, `glofas_request_forecast`, `glofas_get_job_status`, `glofas_list_cached_forecasts`, `glofas_inspect_forecast`, `glofas_query_point_forecast`, and `glofas_summarize_region`.
- Added credential resolution (`~/.cdsapirc` with container environment overrides), deterministic local disk cache with atomic manifest and safe zip unpacking, and NetCDF4 (preferred) + GRIB2 (`cfgrib`/`libeccodes`) hydrological analysis with river-pixel snapping and split control/perturbed ensemble merging.
- Added multi-stage `Dockerfile`, hybrid local-build/GHCR-pull `scripts/install.sh` supporting Claude Code, Antigravity, Codex, and OpenCode, unit/contract test suite (`pytest`, `ruff`, `mypy`), and GitHub Actions CI + GHCR publish workflows.
