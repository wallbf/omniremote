"""Build the wheel consumed by the add-on Dockerfile."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    output = root / "addon" / "wheels"
    output.mkdir(parents=True, exist_ok=True)
    for old in output.glob("omniremote-*.whl"):
        old.unlink()
    subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", str(output), str(root)],
        check=True,
    )
    print("wheel ready in", output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
