"""Entrypoint for the fibra-italia-mcp stdio MCP server.

All logging is routed strictly to stderr so stdout carries only MCP JSON-RPC frames.
"""

from __future__ import annotations

import logging
import sys

from fibra_italia_mcp.normalization import is_env_truthy


def configure_stderr_logging() -> None:
    """Configure root logging exclusively on stderr."""
    debug_enabled = is_env_truthy("FIBRA_ITALIA_DEBUG")
    level = logging.DEBUG if debug_enabled else logging.WARNING
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
    logging.basicConfig(
        level=level,
        handlers=[handler],
        force=True,
    )


def main() -> None:
    """Run the fibra-italia-mcp server over stdio."""
    configure_stderr_logging()
    from fibra_italia_mcp.server import run_stdio

    run_stdio()


if __name__ == "__main__":
    main()
