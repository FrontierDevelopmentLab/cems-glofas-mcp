"""CLI entrypoint for glofas-mcp (stdio MCP server and auth smoke-test)."""

from __future__ import annotations

import argparse
import json
import logging
import sys

from glofas_mcp import __version__
from glofas_mcp.config import Settings
from glofas_mcp.errors import GlofasError
from glofas_mcp.ewds_client import EwdsClient
from glofas_mcp.server import create_server


def _configure_logging(level_name: str) -> None:
    """Configure all Python logging strictly to stderr to protect MCP stdio."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        stream=sys.stderr,
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        force=True,
    )


def _run_check_auth(settings: Settings) -> int:
    """Verify EWDS/CDS credentials and print structured JSON status."""
    client = EwdsClient(settings)
    try:
        info = client.check_authentication()
    except GlofasError as exc:
        print(
            json.dumps({"ok": False, "code": exc.code, "error": exc.message, "hint": exc.hint}),
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        print(
            json.dumps({"ok": False, "code": "unexpected_error", "error": str(exc)}),
            file=sys.stderr,
        )
        return 1

    print(json.dumps({"ok": True, "auth": info}, default=str))
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``glofas-mcp`` and ``python -m glofas_mcp``."""
    parser = argparse.ArgumentParser(
        prog="glofas-mcp",
        description=(
            "Local MCP server exposing CEMS GloFAS forecast services "
            "(cems-glofas-forecast)."
        ),
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Print version and exit.",
    )
    parser.add_argument(
        "--check-auth",
        action="store_true",
        help="Verify EWDS/CDS credentials against the API and exit.",
    )
    args = parser.parse_args(argv)

    if args.version:
        print(f"glofas-mcp {__version__}")
        return 0

    settings = Settings()
    _configure_logging(settings.log_level)

    if args.check_auth:
        return _run_check_auth(settings)

    logger = logging.getLogger("glofas_mcp")
    logger.info("Starting glofas-mcp %s over stdio transport", __version__)
    server = create_server(settings=settings)
    server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
