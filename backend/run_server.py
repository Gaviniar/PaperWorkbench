"""Standalone entry point for PyInstaller-frozen Paper Workbench backend executable."""
from __future__ import annotations

import os
import sys

import uvicorn

if getattr(sys, "frozen", False):
    os.environ.setdefault("PW_PACKAGED", "1")

from app.main import app


def main() -> None:
    host = os.environ.get("PW_HOST", "127.0.0.1").strip() or "127.0.0.1"
    raw_port = os.environ.get("PW_PORT", "8765").strip()
    port = int(raw_port) if raw_port.isdigit() else 8765
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
