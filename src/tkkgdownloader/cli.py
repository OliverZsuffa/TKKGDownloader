"""Command line interface."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .config import ConfigurationError, load_config, resolve_settings
from .downloader import download_episode, download_episode_spotisaver
from .episodes import fetch_catalog, get_episode


def parse_episode_spec(value: str) -> list[int]:
    value = value.strip()
    if not value:
        raise argparse.ArgumentTypeError("Enter an episode number or range, e.g. 1 or 1-10.")
    if "-" in value:
        parts = value.split("-")
        if len(parts) != 2 or not all(part.strip().isdigit() for part in parts):
            raise argparse.ArgumentTypeError("Invalid range. Use the format 1-10.")
        start, end = (int(part.strip()) for part in parts)
        if start < 1 or end < 1:
            raise argparse.ArgumentTypeError("Episode numbers in a range must be positive.")
        if abs(end - start) > 499:
            raise argparse.ArgumentTypeError("A single run is limited to 500 episodes.")
        step = 1 if end >= start else -1
        return list(range(start, end + step, step))
    if not value.isdigit() or int(value) < 1:
        raise argparse.ArgumentTypeError("Episode number must be a positive integer.")
    return [int(value)]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tkkg",
        description="Download a TKKG episode as one MP3 file.",
    )
    parser.add_argument("episodes", type=parse_episode_spec, help="Episode number or inclusive range in either direction, e.g. 1, 1-10, or 10-1")
    parser.add_argument("--output-dir", type=Path, default=None, help="Output directory (default: ./output)")
    parser.add_argument("--overwrite", action="store_true", help="Replace existing output files.")
    parser.add_argument(
        "--provider",
        choices=("yt-dlp", "spotisaver"),
        default=None,
        help="Audio provider (default: yt-dlp). Spotisaver processes selected episodes sequentially.",
    )
    parser.add_argument("--config", type=Path, help="Use an alternative TOML configuration file.")
    parser.add_argument("--show-browser", action="store_true", default=None, help="Show the Spotisaver Chromium window for this run.")
    parser.add_argument("--unmute-browser", action="store_true", default=None, help="Allow audio from the Spotisaver browser for this run.")
    parser.add_argument(
        "--zip-download-retries", type=int, default=None,
        help="Retries after Chromium cancels the final Spotisaver ZIP download (default: 3). Use 0 to disable.",
    )
    parser.add_argument(
        "--diagnostic-dir",
        type=Path,
        help="Preserve Spotisaver source files and build validated audio diagnostics in this new directory.",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        config = load_config(args.config)
    except ConfigurationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    settings = resolve_settings(args, config)
    provider = settings["provider"]
    output_dir = settings["output_dir"]
    show_browser = settings["show_browser"]
    mute_browser_audio = settings["mute_browser_audio"]
    queue_retry_interval_seconds = settings["queue_retry_interval_seconds"]
    queue_reload_after_retries = settings["queue_reload_after_retries"]
    zip_download_retries = settings["zip_download_retries"]

    if zip_download_retries < 0:
        print("ERROR: --zip-download-retries must be a non-negative integer.", file=sys.stderr)
        return 2
    if args.diagnostic_dir is not None and provider != "spotisaver":
        print("ERROR: --diagnostic-dir requires --provider spotisaver.", file=sys.stderr)
        return 2
    if args.diagnostic_dir is not None and len(args.episodes) != 1:
        print("ERROR: Diagnostic mode accepts exactly one episode per run.", file=sys.stderr)
        return 2
    try:
        catalog = fetch_catalog()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    failures = 0
    completed = 0
    for number in args.episodes:
        try:
            episode = get_episode(catalog, number)
            print(f"\n=== TKKG {episode.number:03d}: {episode.title} ===")
            downloader = download_episode_spotisaver if provider == "spotisaver" else download_episode
            result = downloader(
                episode,
                output_dir,
                overwrite=args.overwrite,
                **(
                    {
                        "diagnostic_dir": args.diagnostic_dir,
                        "show_browser": show_browser,
                        "mute_browser_audio": mute_browser_audio,
                        "queue_retry_interval_seconds": queue_retry_interval_seconds,
                        "queue_reload_after_retries": queue_reload_after_retries,
                        "zip_download_retries": zip_download_retries,
                    }
                    if provider == "spotisaver"
                    else {}
                ),
            )
            if result is not None:
                completed += 1
        except Exception as exc:
            failures += 1
            print(f"ERROR episode {number}: {exc}", file=sys.stderr)

    print(f"\nFinished. Created or already present: {completed}. Failed: {failures}.")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
