"""Headless Qt-free CLI for diagnostics and the OpenRGB UDP -> MR Star bridge.

Usage:
  python -m aymashtain.bridge.cli --diagnostics
  python -m aymashtain.bridge.cli --diagnostics --json-out report.json
  python -m aymashtain.bridge.cli --port 1920 --throttle-ms 70 --dry-run
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Sequence

from .. import diagnostics
from .openrgb_udp import DEFAULT_THROTTLE_MS, DEFAULT_UDP_HOST, DEFAULT_UDP_PORT, OpenRGBUDPBridge


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aymashtain.bridge.cli",
        description="Headless OpenRGB UDP -> MR Star bridge and diagnostics CLI (Qt-free).",
    )
    parser.add_argument("--host", default=DEFAULT_UDP_HOST, help="UDP bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_UDP_PORT, help="UDP bind port (default: 1920)")
    parser.add_argument(
        "--throttle-ms",
        type=float,
        default=DEFAULT_THROTTLE_MS,
        help="Minimum interval between forwarded frames in ms (default: 70)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print translated MR Star frames to stdout instead of opening BLE",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=0.0,
        help="Optional seconds to run before exiting cleanly (0 = run until Ctrl+C)",
    )
    parser.add_argument(
        "--diagnostics",
        action="store_true",
        help="Print read-only diagnostics report and exit",
    )
    parser.add_argument(
        "--check-ollama",
        action="store_true",
        help="Include local Ollama model probe when running --diagnostics",
    )
    parser.add_argument(
        "--json-out",
        default="",
        help="Optional path to export JSON diagnostics report",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.diagnostics:
        report = diagnostics.collect_diagnostics(check_ollama=args.check_ollama)
        print(diagnostics.format_diagnostics_text(report))
        if args.json_out:
            out_path = diagnostics.export_diagnostics_json(report, args.json_out)
            print(f"\nSaved JSON diagnostics to: {out_path}")
        return 0

    def sink(frames: list[tuple[str, str]]) -> None:
        formatted = " ".join(f"{label}={hx}" for label, hx in frames)
        print(f"[MRStar] {formatted}", flush=True)

    bridge = OpenRGBUDPBridge(
        sink,
        host=args.host,
        port=args.port,
        min_interval_ms=args.throttle_ms,
    )
    bound_port = bridge.start()
    mode = "dry-run" if args.dry_run else "stdout-sink"
    print(f"OpenRGB UDP bridge listening on {bridge.host}:{bound_port} ({mode})", flush=True)
    try:
        if args.duration > 0:
            time.sleep(args.duration)
        else:
            while True:
                time.sleep(0.25)
    except KeyboardInterrupt:
        pass
    finally:
        bridge.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
