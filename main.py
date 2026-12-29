"""Sandbox entrypoint: copy PREDICTED.json to the output directory.

Runs offline with no secrets. The live trading bot is bot.py, which runs
on the entrant's own machine against predicted.gg.
"""

import os
import shutil
from pathlib import Path


def main() -> None:
    src = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot")) / "PREDICTED.json"
    if not src.exists():
        src = Path(__file__).resolve().parent / "PREDICTED.json"
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / "PREDICTED.json"
    data = src.read_bytes()
    dst.write_bytes(data)
    os.chmod(dst, 0o644)


if __name__ == "__main__":
    main()
