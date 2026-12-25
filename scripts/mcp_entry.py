"""Entrypoint wrapper for the local-fallback Stdio MCP server."""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from local_fallback.mcp_server import main

if __name__ == "__main__":
    raise SystemExit(main())
