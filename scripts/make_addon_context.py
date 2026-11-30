"""Assemble the Docker context Home Assistant expects for the add-on."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path


def build_context(destination: str | Path) -> Path:
    root = Path(__file__).resolve().parent.parent
    target = Path(destination)
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    for name in ("Dockerfile", "run.sh", "config.yaml", "build.yaml", "DOCS.md"):
        shutil.copy2(root / "addon" / name, target / name)
    shutil.copytree(root / "addon" / "translations", target / "translations")
    shutil.copy2(root / "README.md", target / "README.md")
    shutil.copy2(root / "LICENSE", target / "LICENSE")
    shutil.copytree(
        root / "addon" / "wheels",
        target / "wheels",
        ignore=shutil.ignore_patterns("*.tmp"),
    )
    return target


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    destination = arguments[0] if arguments else "build/addon-context"
    target = build_context(destination)
    print(f"add-on context ready: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
