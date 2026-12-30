"""Check the versions consumed by Python, Vite, Electron and the installer."""
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def check():
    version = (ROOT / "VERSION").read_text(encoding="utf8").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("VERSION must contain a stable version")
    for folder in ("frontend", "desktop"):
        manifest = json.loads((ROOT / folder / "package.json").read_text(encoding="utf8"))
        lock = json.loads((ROOT / folder / "package-lock.json").read_text(encoding="utf8"))
        if any(item["version"] != version for item in (manifest, lock, lock["packages"][""])):
            raise ValueError(f"Check {folder} manifest and lock file versions")
    for file in ("pyproject.toml", "uv.lock"):
        data = (ROOT / "backend" / file).read_text(encoding="utf8")
        if f'name = "paper-workbench-backend"\nversion = "{version}"' not in data:
            raise ValueError(f"Check backend/{file}")
    print("Paper Workbench", version)


if __name__ == "__main__":
    check()
