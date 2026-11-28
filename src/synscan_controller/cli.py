"""Command-line entry point for synscan-controller.

Also runnable as ``uv run python -m synscan_controller``.
"""

from __future__ import annotations

import argparse
import sys


def build_parser() -> argparse.ArgumentParser:
    return argparse.ArgumentParser(
        prog="synscan-controller",
        description=(
            "Controller for Sky-Watcher SynScan mounts over the SynScan "
            "WiFi adapter."
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    parser.parse_args(argv)
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
