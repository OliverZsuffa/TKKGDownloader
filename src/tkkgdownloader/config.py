"""User-level TOML configuration and validation."""

from __future__ import annotations

import os
from pathlib import Path
import tomllib
from typing import Any


class ConfigurationError(ValueError):
    """Raised when the user configuration cannot be read or validated."""


_ALLOWED_KEYS = {
    "default_provider",
    "output_dir",
    "show_browser",
    "mute_browser_audio",
    "queue_retry_interval_seconds",
    "queue_reload_after_retries",
    "zip_download_retries",
}


def default_config_path() -> Path:
    """Return the platform-appropriate per-user configuration path."""
    if os.name == "nt":
        root = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
        return root / "TKKGDownloader" / "config.toml"
    root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return root / "tkkgdownloader" / "config.toml"


def load_config(path: Path | None = None) -> dict[str, Any]:
    """Load optional TOML settings, rejecting malformed or unsupported values."""
    config_path = Path(path).expanduser() if path is not None else default_config_path()
    try:
        with config_path.open("rb") as stream:
            values = tomllib.load(stream)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as exc:
        raise ConfigurationError(f"Invalid TOML in {config_path}: {exc}") from exc
    except OSError as exc:
        raise ConfigurationError(f"Could not read configuration file {config_path}: {exc}") from exc

    unknown = sorted(set(values) - _ALLOWED_KEYS)
    if unknown:
        raise ConfigurationError(
            f"Unknown configuration key(s) in {config_path}: {', '.join(unknown)}. "
            f"Supported keys: {', '.join(sorted(_ALLOWED_KEYS))}."
        )

    provider = values.get("default_provider")
    if provider is not None and (not isinstance(provider, str) or provider not in {"yt-dlp", "spotisaver"}):
        raise ConfigurationError("default_provider must be either 'yt-dlp' or 'spotisaver'.")

    output_dir = values.get("output_dir")
    if output_dir is not None and (not isinstance(output_dir, str) or not output_dir.strip()):
        raise ConfigurationError("output_dir must be a non-empty string.")

    for key in ("queue_retry_interval_seconds", "queue_reload_after_retries"):
        if key in values and (type(values[key]) is not int or values[key] <= 0):
            raise ConfigurationError(f"{key} must be a positive integer.")
    if "zip_download_retries" in values and (
        type(values["zip_download_retries"]) is not int or values["zip_download_retries"] < 0
    ):
        raise ConfigurationError("zip_download_retries must be a non-negative integer.")

    for key in ("show_browser", "mute_browser_audio"):
        if key in values and type(values[key]) is not bool:
            raise ConfigurationError(f"{key} must be true or false.")

    return values


def resolve_settings(args: Any, config: dict[str, Any]) -> dict[str, Any]:
    """Apply CLI, config-file, and built-in precedence in one place."""
    return {
        "provider": args.provider or config.get("default_provider", "yt-dlp"),
        "output_dir": args.output_dir or Path(config.get("output_dir", "output")),
        "show_browser": (
            args.show_browser
            if args.show_browser is not None
            else config.get("show_browser", False)
        ),
        "mute_browser_audio": (
            not args.unmute_browser
            if args.unmute_browser is not None
            else config.get("mute_browser_audio", True)
        ),
        "queue_retry_interval_seconds": config.get("queue_retry_interval_seconds", 25),
        "queue_reload_after_retries": config.get("queue_reload_after_retries", 5),
        "zip_download_retries": (
            args.zip_download_retries
            if getattr(args, "zip_download_retries", None) is not None
            else config.get("zip_download_retries", 3)
        ),
    }
