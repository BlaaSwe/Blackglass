"""Start Blackglass in the foreground on Windows, Linux or macOS."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

from demo_data import bootstrap

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--skip-build", action="store_true", help="use prebuilt release binaries")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    if not args.skip_build:
        subprocess.run(["cargo", "build", "--release", "--locked"], cwd=ROOT, check=True)
    suffix = ".exe" if os.name == "nt" else ""
    folder = ROOT / "target/release"
    if not all((folder / (name + suffix)).is_file() for name in ("btc-quant-lab", "quant-replay")):
        parser.error("Build both release binaries with cargo build --release --locked first.")
    bootstrap()
    exe = folder / ("btc-quant-lab" + suffix)
    try:
        return subprocess.call([str(exe), "--root", str(ROOT), "--port", str(args.port),
                                "--python", sys.executable], cwd=ROOT)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
