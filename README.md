# glofas-mcp

Local Python [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server exposing forecast services from the Copernicus Emergency Management Service (CEMS) **Global Flood Awareness System (GloFAS)** (`cems-glofas-forecast` on the Early Warning Data Store).

- **Containerized:** Ships as a self-contained Docker image bundling Python, `ecmwf-datastores-client`, `xarray`, `netCDF4`/`h5netcdf`, and `cfgrib`/`libeccodes` (both NetCDF4 and GRIB2 supported out of the box).
- **Standard `stdio` MCP subprocess:** Works directly with **Claude Code**, **Antigravity**, **Codex**, **OpenCode**, and any MCP-compatible client.
- **Timeout-safe & cached:** Supports asynchronous EWDS job submission/polling plus deterministic local caching across turns and sessions.
- **Hydrology-aware:** Includes river-pixel snapping for point queries, ensemble quantile statistics, and regional hotspot summarization.

---

## Prerequisites

1. **Docker** (Docker Engine or Docker Desktop) running locally.
2. A **Copernicus Early Warning Data Store (EWDS)** account and Personal Access Token:
   - Register / get your API token at [https://ewds.climate.copernicus.eu/profile](https://ewds.climate.copernicus.eu/profile).
   - Accept the `cems-glofas-forecast` Terms of Use at [https://ewds.climate.copernicus.eu/datasets/cems-glofas-forecast](https://ewds.climate.copernicus.eu/datasets/cems-glofas-forecast).

---

## Quick Installation

### Option 1: From a local clone (builds Docker image locally)

```bash
git clone https://github.com/FrontierDevelopmentLab/cems-glofas-mcp.git
cd cems-glofas-mcp
./scripts/install.sh
```

### Option 2: Pull prebuilt multi-arch image from GHCR (once published)

```bash
curl -fsSL https://raw.githubusercontent.com/FrontierDevelopmentLab/cems-glofas-mcp/main/scripts/install.sh | bash
```

*(Uses `ghcr.io/frontierdevelopmentlab/cems-glofas-mcp:latest` by default and falls back to cloning and building locally if the image is not yet published.)*

During installation, `scripts/install.sh` will:
1. Build (or pull) the `glofas-mcp` Docker image.
2. Prompt for your EWDS/CDS API URL (default `https://ewds.climate.copernicus.eu/api`) and API key, writing `~/.cdsapirc` with `chmod 600` (if `~/.cdsapirc` already points to a non-EWDS endpoint, it offers to save EWDS credentials to `~/.ewdsapirc` instead).
3. Verify your credentials against EWDS (`--check-auth`).
4. Register the `stdio` MCP server in your chosen coding agent(s).

---

## Manual Agent Configuration

Replace `/ABS/PATH/TO/.cdsapirc` and `/ABS/PATH/TO/.cache/glofas-mcp` with absolute paths (MCP clients do not shell-expand `$HOME`). On Linux, include `"--user", "<uid>:<gid>"` so the container can read your `chmod 600` credentials file and write to the cache directory. You can use either the locally built `glofas-mcp:latest` image or `ghcr.io/frontierdevelopmentlab/cems-glofas-mcp:latest`.

### Claude Code

```bash
claude mcp add --transport stdio glofas -- \
  docker run -i --rm \
  -e HOME=/home/mcp \
  -e GLOFAS_CACHE_DIR=/data/cache \
  -v "$HOME/.cdsapirc:/home/mcp/.cdsapirc:ro" \
  -v "$HOME/.cache/glofas-mcp:/data/cache" \
  glofas-mcp:latest
```

### Antigravity (`~/.gemini/config/mcp_config.json`)

*(For workspace-only setup, place the same file at `<workspace>/.agents/mcp_config.json`.)*

```json
{
  "mcpServers": {
    "glofas": {
      "command": "docker",
      "args": [
        "run", "-i", "--rm",
        "-e", "HOME=/home/mcp",
        "-e", "GLOFAS_CACHE_DIR=/data/cache",
        "-v", "/ABS/PATH/TO/.cdsapirc:/home/mcp/.cdsapirc:ro",
        "-v", "/ABS/PATH/TO/.cache/glofas-mcp:/data/cache",
        "glofas-mcp:latest"
      ],
      "disabled": false,
      "timeoutSeconds": 600
    }
  }
}
```

### Codex (`~/.codex/config.toml`)

```toml
[mcp_servers.glofas]
command = "docker"
args = [
  "run", "-i", "--rm",
  "-e", "HOME=/home/mcp",
  "-e", "GLOFAS_CACHE_DIR=/data/cache",
  "-v", "/ABS/PATH/TO/.cdsapirc:/home/mcp/.cdsapirc:ro",
  "-v", "/ABS/PATH/TO/.cache/glofas-mcp:/data/cache",
  "glofas-mcp:latest"
]
```

### OpenCode (`~/.config/opencode/opencode.json`)

```json
{
  "mcp": {
    "glofas": {
      "type": "local",
      "command": [
        "docker", "run", "-i", "--rm",
        "-e", "HOME=/home/mcp",
        "-e", "GLOFAS_CACHE_DIR=/data/cache",
        "-v", "/ABS/PATH/TO/.cdsapirc:/home/mcp/.cdsapirc:ro",
        "-v", "/ABS/PATH/TO/.cache/glofas-mcp:/data/cache",
        "glofas-mcp:latest"
      ],
      "enabled": true
    }
  }
}
```

---

## Container Environment Overrides

Credentials are resolved in the following precedence order:

1. Direct environment variables: `GLOFAS_API_URL` / `ECMWF_DATASTORES_URL` / `CDSAPI_URL` and `GLOFAS_API_KEY` / `ECMWF_DATASTORES_KEY` / `CDSAPI_KEY`.
2. RC file override env vars: `GLOFAS_CDSAPIRC` → `CDSAPI_RC` → `ECMWF_DATASTORES_RC_FILE`.
3. Default files: `~/.cdsapirc` → `~/.ecmwfdatastoresrc`.

Other container settings (`GLOFAS_*`):
- `GLOFAS_CACHE_DIR` (default `/data/cache` in Docker, `~/.cache/glofas-mcp` locally)
- `GLOFAS_DEFAULT_WAIT_SECONDS` (default `30`)
- `GLOFAS_MAX_BBOX_AREA_DEG2` (default `2500.0`)
- `GLOFAS_LOG_LEVEL` (default `INFO`, always routed to `stderr`)

---

## Exposed MCP Tools (v0.1)

| Tool | Description |
| :--- | :--- |
| `glofas_get_dataset_info` | Fetch live `cems-glofas-forecast` coverage, variables, formats, and licences from EWDS. |
| `glofas_check_constraints` | Validate partial request parameters against EWDS constraints to discover valid days/lead times/variables. |
| `glofas_request_forecast` | Submit or reuse a cached forecast retrieval (prefers NetCDF when available, falls back to GRIB2; waits up to `wait_seconds`, returning `pending` + `request_id` if still queued). |
| `glofas_get_job_status` | Poll an in-flight EWDS `request_id` and cache the downloaded dataset when ready. |
| `glofas_list_cached_forecasts` | List locally cached forecast datasets available for immediate analysis. |
| `glofas_inspect_forecast` | Inspect dimensions, bounds, resolution, timestamps, ensemble count, and variable stats of a cached dataset. |
| `glofas_query_point_forecast` | Extract a point forecast time series (`control` + ensemble `mean`/`median`/`p10`–`p90`/`min`/`max`) with optional river-pixel snapping (`snap_radius_deg`). |
| `glofas_summarize_region` | Compute regional forecast timeline and rank the top-K highest-discharge river cells. |

---

## Example Questions to Ask Your Agent

Once `glofas` is connected to Claude Code, Antigravity, Codex, or OpenCode, you can ask natural-language questions such as:

1. **Check dataset availability & parameters**
   > *"What is the latest available forecast date in `cems-glofas-forecast`, and what variables, product types, and lead times are supported?"*

2. **Point river discharge forecast with ensemble uncertainty**
   > *"Fetch the latest 10-day GloFAS river discharge forecast for the Danube around Vienna (`48.21, 16.37`), snap to the nearest river channel pixel, and summarize the daily control forecast, ensemble median, and p10–p90 range in m³/s."*

3. **Regional flood hotspot screening**
   > *"Download the latest 7-day operational GloFAS forecast for Northern Italy (`[46.5, 7.0, 44.0, 13.5]`) and rank the top 5 river hotspot locations by peak discharge, including each location's peak lead time and ensemble p90."*

4. **Multi-station comparison (reusing cached forecasts)**
   > *"Using the cached forecast for the Danube basin, compare predicted peak discharge and forecast uncertainty across Passau (`48.57, 13.46`), Linz (`48.31, 14.29`), and Vienna (`48.21, 16.37`)."*

5. **Multi-variable hydrological context**
   > *"For the Alpine region (`[47.8, 6.0, 45.5, 13.0]`), fetch the latest 5-day forecast for river discharge and root-zone soil wetness index, and summarize whether peak river flows coincide with high soil saturation."*

6. **Combine GloFAS data with code & plotting**
   > *"Retrieve the 15-day GloFAS ensemble river discharge forecast for the Rhine at Cologne (`50.94, 6.96`), then write a Python script to plot the control forecast, ensemble median, and p10–p90 fan chart to `rhine_forecast.png`."*

   Example output produced directly by an agent using `glofas-mcp`:

   ![15-day CEMS GloFAS ensemble river discharge forecast for the Rhine at Cologne](imgs/rhine_forecast.png)

7. **GloFAS forecast animation**
   > *"Make a gif into `po_forecasts.gif` of the GloFAS river discharge forecasts in the Po basin for the next 15 days. each frame must be a map with the discharge forcasts overimposed on satellite image with openstreetmaps transparency."*

   Example output produced directly by an agent using `glofas-mcp`:

   ![15-day CEMS GloFAS ensemble river discharge forecast for the Po basin](imgs/po_forecasts.gif)
   

---

## Development

```bash
uv venv
uv pip install -e ".[dev]"
ruff check src tests
mypy src
pytest -v
```
