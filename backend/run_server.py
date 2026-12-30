"""Standalone entry point for PyInstaller-frozen Paper Workbench backend executable.

Supports:
  - Normal HTTP/WebSocket backend server (default)
  - Zero-dependency stdio MCP bridge (`--mcp` or `--mcp-server`) for packaged desktop users
"""
from __future__ import annotations

import os
import sys


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if any(flag in ("--mcp", "--mcp-server") for flag in args):
        from app.mcp_server import main as mcp_main

        mcp_main()
        return

    if getattr(sys, "frozen", False):
        os.environ.setdefault("PW_PACKAGED", "1")
        os.environ.setdefault("PW_BACKEND_EXE", sys.executable)

    import uvicorn
    from app.main import app
    from app.services.settings_store import write_runtime_info

    host = os.environ.get("PW_HOST", "127.0.0.1").strip() or "127.0.0.1"
    raw_port = os.environ.get("PW_PORT", "8765").strip()
    port = int(raw_port) if raw_port.isdigit() else 8765
    try:
        write_runtime_info(
            f"http://{host}:{port}",
            pid=os.getpid(),
            packaged=bool(getattr(sys, "frozen", False) or os.environ.get("PW_PACKAGED") == "1"),
            backend_exe=sys.executable if getattr(sys, "frozen", False) else "",
        )
    except Exception:
        pass
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
