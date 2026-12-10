"""Compatibility launcher for installations that still invoke python -m studio.server."""
import os
from pathlib import Path
import shutil
import sys


def main():
    root = Path(__file__).resolve().parents[1]
    binary = root / "target/release/neuronsim-studio"
    if not binary.is_file():
        binary = shutil.which("neuronsim-studio")
    if not binary:
        raise SystemExit("Build the Studio server with cargo build --release --locked --target-dir target")
    os.chdir(root)
    os.execv(binary, [str(binary), *sys.argv[1:]])


if __name__ == "__main__":
    main()
