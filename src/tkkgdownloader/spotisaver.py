"""Visible Playwright integration for Spotisaver's public album page."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import logging
import os
import re
import sys
import time
import traceback
from typing import Any
import unicodedata

from .audio_import import import_audio_files

SPOTISAVER_ALBUM_URL = "https://spotisaver.net/en/album/{album_id}/"


def _browser_launch_options(*, show_browser: bool = False, mute_browser_audio: bool = True) -> dict[str, Any]:
    """Build explicit Chromium launch options for the Spotisaver workflow."""
    options: dict[str, Any] = {"headless": not show_browser}
    if mute_browser_audio:
        options["args"] = ["--mute-audio"]
    return options


def _normalize(value: str) -> str:
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "", value)


_ACTIVE_PROGRESS_REPORTER: Any | None = None
_ACTIVE_RUN_STARTED: float | None = None
_ACTIVE_DIAGNOSTIC_LOGGER: logging.Logger | None = None


class _ProgressReporter:
    """Keep normal terminal output concise and colour it by semantic state."""

    _COLOURS = {
        "info": "\033[36m",
        "warning": "\033[33m",
        "success": "\033[32m",
        "error": "\033[31m",
        "muted": "\033[90m",
    }
    _RESET = "\033[0m"

    def __init__(self) -> None:
        try:
            self.interactive = bool(sys.stdout.isatty())
        except (AttributeError, OSError):
            self.interactive = False
        self.colour = (
            self.interactive
            and os.environ.get("TERM", "").lower() != "dumb"
            and not os.environ.get("NO_COLOR")
        )
        self.active_line = False
        self.last_line: str | None = None
        self.last_visible_length = 0
        self.last_report = time.monotonic()
        self.queue_wait_started: float | None = None
        self.queue_wait_last_line: str | None = None
        self.transfer_completed = False

    def _style(self, value: str, tone: str) -> str:
        colour = self._COLOURS.get(tone)
        return f"{colour}{value}{self._RESET}" if self.colour and colour else value

    def _elapsed_suffix(self) -> str:
        started = globals().get("_ACTIVE_RUN_STARTED")
        return f"  |  Total elapsed {_format_duration(time.monotonic() - started)}" if started is not None else ""

    def stage(self, message: str, tone: str = "info") -> None:
        self.finish()
        print(self._style(message + self._elapsed_suffix(), tone), flush=True)

    def update(self, snapshot: dict[str, str], started: float) -> None:
        line = _render_progress_bar(snapshot)
        if line is None:
            return
        line += self._elapsed_suffix()
        if self.colour:
            line = re.sub(
                r"\[(█*)(░*)\]",
                lambda match: "["
                + self._style(match.group(1), "success")
                + self._style(match.group(2), "muted")
                + "]",
                line,
            )
            line = re.sub(r"(ETA .+)$", lambda match: self._style(match.group(1), "info"), line)
        if self.interactive:
            if line == self.last_line:
                return
            visible_line = re.sub(r"\x1b\[[0-9;]*m", "", line)
            padding = " " * max(0, self.last_visible_length - len(visible_line))
            print("\r" + line + padding, end="", flush=True)
            self.active_line = True
            self.last_line = line
            self.last_visible_length = len(visible_line)
        elif time.monotonic() - self.last_report >= 15 and line != self.last_line:
            print(line, flush=True)
            self.last_report = time.monotonic()
            self.last_line = line

    def start_queue_wait(self) -> None:
        self.queue_wait_started = time.monotonic()
        self.queue_wait_last_line = None
        self.update_queue_wait()

    def update_queue_wait(self) -> None:
        if self.queue_wait_started is None:
            return
        elapsed = int(time.monotonic() - self.queue_wait_started)
        line = f"Waiting for download slot... {elapsed // 60}m {elapsed % 60:02d}s elapsed{self._elapsed_suffix()}"
        if self.interactive:
            if line != self.queue_wait_last_line:
                padding = " " * max(0, self.last_visible_length - len(line))
                print("\r" + line + padding, end="", flush=True)
                self.active_line = True
                self.queue_wait_last_line = line
                self.last_visible_length = len(line)

    def finish_queue_wait(self) -> float:
        if self.queue_wait_started is None:
            return 0.0
        elapsed = max(0.0, time.monotonic() - self.queue_wait_started)
        if self.interactive:
            self.finish()
        elif elapsed >= 1:
            seconds = int(elapsed)
            print(
                f"Waiting for download slot... {seconds // 60}m {seconds % 60:02d}s elapsed",
                flush=True,
            )
        self.queue_wait_started = None
        self.queue_wait_last_line = None
        return elapsed

    def finish(self) -> None:
        if self.active_line:
            print(flush=True)
            self.active_line = False
            self.last_visible_length = 0
            self.last_line = None
            self.queue_wait_last_line = None

    def update_transfer(self, received: int, total: int | None) -> None:
        received = max(0, int(received))
        total = int(total) if total is not None and int(total) > 0 else None
        received_text = _format_bytes(received)
        if total is None:
            line = f"Downloading ZIP... {received_text} received"
        else:
            percentage = min(100, round(received * 100 / total))
            filled = round(20 * percentage / 100)
            bar = "█" * filled + "░" * (20 - filled)
            line = f"[{bar}]  {percentage}%  {received_text} / {_format_bytes(total)}"
        if self.colour and total is not None:
            line = re.sub(r"\[(█*)(░*)\]", lambda m: "[" + self._style(m.group(1), "success") + self._style(m.group(2), "muted") + "]", line)
        line += self._elapsed_suffix()
        if self.interactive:
            visible_line = re.sub(r"\x1b\[[0-9;]*m", "", line)
            padding = " " * max(0, self.last_visible_length - len(visible_line))
            print("\r" + line + padding, end="", flush=True)
            self.active_line = True
            self.last_visible_length = len(visible_line)
        # Redirected output is emitted once by finish_transfer, not once per CDP event.

    def update_task(self, label: str, current: int, total: int) -> None:
        total = max(1, int(total))
        current = max(0, min(int(current), total))
        percentage = round(current * 100 / total)
        filled = round(20 * percentage / 100)
        bar = "█" * filled + "░" * (20 - filled)
        line = f"{label:<24} [{bar}] {percentage:3d}%  {current}/{total}{self._elapsed_suffix()}"
        if self.colour:
            line = re.sub(r"\[(█*)(░*)\]", lambda m: "[" + self._style(m.group(1), "success") + self._style(m.group(2), "muted") + "]", line)
        if self.interactive:
            visible = re.sub(r"\x1b\[[0-9;]*m", "", line)
            padding = " " * max(0, self.last_visible_length - len(visible))
            print("\r" + line + padding, end="", flush=True)
            self.active_line = True
            self.last_visible_length = len(visible)
            self.last_line = line
        elif current == total or time.monotonic() - self.last_report >= 2:
            print(line, flush=True)
            self.last_report = time.monotonic()

    def finish_transfer(self, received: int, total: int | None) -> None:
        self.transfer_completed = True
        if not self.interactive:
            received_text = _format_bytes(received)
            if total and total > 0:
                percentage = min(100, round(received * 100 / total))
                filled = round(20 * percentage / 100)
                bar = "█" * filled + "░" * (20 - filled)
                line = f"[{bar}]  {percentage}%  {received_text} / {_format_bytes(total)}"
            else:
                line = f"ZIP transfer complete  {received_text} received"
            print(line + self._elapsed_suffix(), flush=True)


def _format_bytes(value: int) -> str:
    amount = float(max(0, value))
    for unit in ("B", "KB", "MB", "GB"):
        if amount < 1024 or unit == "GB":
            return f"{amount:.1f} {unit}" if unit != "B" else f"{int(amount)} B"
        amount /= 1024
    return f"{amount:.1f} GB"


def _format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:d}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes:d}m {secs:02d}s"
    return f"{secs}s"


def start_run_timer(started: float | None = None) -> None:
    global _ACTIVE_RUN_STARTED
    _ACTIVE_RUN_STARTED = started if started is not None else time.monotonic()


def finish_run_timer(success: bool) -> None:
    global _ACTIVE_RUN_STARTED
    reporter = globals().get("_ACTIVE_PROGRESS_REPORTER")
    if reporter is not None:
        reporter.finish()
    started = _ACTIVE_RUN_STARTED
    if started is not None:
        label = "Completed" if success else "Stopped"
        print(f"{label}. Total elapsed time: {_format_duration(time.monotonic() - started)}.", flush=True)
    _ACTIVE_RUN_STARTED = None


def report_progress(label: str, current: int, total: int) -> None:
    reporter = globals().get("_ACTIVE_PROGRESS_REPORTER")
    if reporter is None:
        reporter = _ProgressReporter()
        globals()["_ACTIVE_PROGRESS_REPORTER"] = reporter
    reporter.update_task(label, current, total)


def _create_diagnostic_logger(episode_number: int | None) -> tuple[logging.Logger, Path]:
    """Create a unique persistent log outside the temporary download workspace."""
    if os.name == "nt":
        log_dir = Path.home() / "TKKGDownloader" / "logs"
    else:
        log_dir = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
        log_dir = log_dir / "tkkgdownloader" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    episode = f"{episode_number:03d}" if episode_number is not None else "unknown"
    path = log_dir / f"spotisaver-{episode}-{stamp}.log"
    logger = logging.getLogger(f"tkkgdownloader.spotisaver.{episode}.{stamp}")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.info("Diagnostic log initialized for episode %s.", episode if episode_number is not None else "unknown")
    for active_handler in logger.handlers:
        active_handler.flush()
    if not path.is_file():
        raise OSError(f"Diagnostic log file was not created: {path}")
    return logger, path


def _log(message: str, started: float | None = None) -> None:
    """Write browser and workflow diagnostics to the persistent run log only."""
    logger = globals().get("_ACTIVE_DIAGNOSTIC_LOGGER")
    timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
    elapsed = f" +{time.monotonic() - started:.1f}s" if started is not None else ""
    if logger is not None:
        logger.info("[%s%s] %s", timestamp, elapsed, message)


def report_stage(message: str, tone: str = "info") -> None:
    """Write a concise user-facing status message."""
    global _ACTIVE_PROGRESS_REPORTER
    if _ACTIVE_PROGRESS_REPORTER is None:
        _ACTIVE_PROGRESS_REPORTER = _ProgressReporter()
    _ACTIVE_PROGRESS_REPORTER.stage(message, tone)


def finish_console_output() -> None:
    """Finish an active progress line after the final merge stage."""
    reporter = globals().get("_ACTIVE_PROGRESS_REPORTER")
    if reporter is not None:
        reporter.finish()


def _log_selector_state(page: Any, selector: str) -> int:
    """Log the count and visible details for a selector, without failing discovery."""
    try:
        locator = page.locator(selector)
        count = locator.count()
    except Exception as exc:
        _log(f"Selector diagnostic failed for {selector!r}: {type(exc).__name__}: {exc}")
        return 0

    _log(f"Selector {selector!r}: {count} match(es)")
    for index in range(min(count, 5)):
        candidate = locator.nth(index)
        try:
            visible = candidate.is_visible()
        except Exception as exc:
            visible = f"error: {type(exc).__name__}: {exc}"
        try:
            label = candidate.inner_text(timeout=2_000).strip().replace("\n", " ")[:160]
        except Exception:
            label = ""
        attributes = {}
        for name in ("id", "class", "aria-label", "title", "onclick"):
            try:
                value = candidate.get_attribute(name)
            except Exception:
                value = None
            if value:
                attributes[name] = value[:180]
        _log(
            f"  match {index + 1}: visible={visible!r}, text={label!r}, "
            f"attributes={attributes!r}"
        )
    return count


def _read_download_modal(page: Any) -> dict[str, str]:
    """Read status, progress, ETA, and visible controls from Spotisaver's modal."""
    return page.evaluate(
        """() => {
            const read = (selector) => {
                const element = document.querySelector(selector);
                if (!element) return "";
                const style = window.getComputedStyle(element);
                if (style.display === "none" || style.visibility === "hidden") return "";
                return (element.innerText || element.textContent || "").trim();
            };
            const progress = document.querySelector("#downloadProgress");
            const progressText = progress
                ? [progress.getAttribute("aria-valuenow"), progress.style.width]
                    .filter(Boolean).join(" ")
                : "";
            const eta = document.querySelector("#est_timeModalBody");
            const etaStyle = eta ? window.getComputedStyle(eta) : null;
            const etaVisible = Boolean(eta && etaStyle.display !== "none" && etaStyle.visibility !== "hidden");
            const etaPart = (name) => {
                if (!etaVisible) return "";
                const element = eta.querySelector('[data-eta-part="' + name + '"]');
                if (!element) return "";
                const text = (element.innerText || element.textContent || "").trim();
                const match = text.match(/\\d+/);
                return match ? match[0] : "";
            };
            const retryControls = Array.from(
                document.querySelectorAll(".modal.show button, .modal.show a")
            ).filter((element) => {
                const style = window.getComputedStyle(element);
                return style.display !== "none" && style.visibility !== "hidden";
            }).map((element) => ({
                text: (element.innerText || element.textContent || "").trim(),
                id: element.id || "",
                aria: element.getAttribute("aria-label") || "",
                disabled: Boolean(element.disabled)
            }));
            return {
                status: read("#downloadStatusText"),
                log: read("#downloadMiniLog"),
                failed: read("#downloadFailedBadge"),
                progress: progressText,
                eta: etaVisible ? (eta.innerText || eta.textContent || "").trim() : "",
                eta_template: etaVisible ? (eta.getAttribute("data-eta-template") || "") : "",
                eta_minutes: etaPart("minutes"),
                eta_seconds: etaPart("seconds"),
                controls: JSON.stringify(retryControls)
            };
        }"""
    )


def _parse_track_progress(snapshot: dict[str, str]) -> tuple[int, int, int] | None:
    """Return completed tracks, total tracks, and percentage from a modal snapshot."""
    match = re.search(r"Downloaded\s+(\d+)\s+of\s+(\d+)", snapshot.get("status", ""), re.I)
    if match:
        completed, total = int(match.group(1)), int(match.group(2))
        if total > 0 and 0 <= completed <= total:
            return completed, total, round(completed * 100 / total)

    progress = snapshot.get("progress", "")
    value = re.search(r"(\d+(?:\.\d+)?)", progress)
    if value:
        percentage = max(0, min(100, round(float(value.group(1)))))
        return percentage, 100, percentage
    return None


def _format_eta(snapshot: dict[str, str]) -> str | None:
    """Format a visible ETA without treating it as a completion signal."""
    raw_minutes = snapshot.get("eta_minutes", "").strip()
    raw_seconds = snapshot.get("eta_seconds", "").strip()
    try:
        if raw_seconds:
            minute_match = re.search(r"\d+", raw_minutes)
            second_match = re.search(r"\d+", raw_seconds)
            if not second_match:
                return None
            minutes = int(minute_match.group(0)) if minute_match else 0
            seconds = int(second_match.group(0))
        else:
            eta_text = re.sub(r"\s+", " ", snapshot.get("eta", "").strip())
            match = re.search(r"(?:(\d+)\s*m(?:in)?\s*)?(\d+)\s*s(?:ec)?", eta_text, re.I)
            if not match:
                return None
            minutes = int(match.group(1) or "0")
            seconds = int(match.group(2))
    except (TypeError, ValueError):
        return None
    if minutes < 0 or not 0 <= seconds <= 59 or (minutes == 0 and seconds == 0):
        return None
    return f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"


def _render_progress_bar(snapshot: dict[str, str], width: int = 20) -> str | None:
    """Render a compact progress line using only values currently known."""
    progress = _parse_track_progress(snapshot)
    if progress is None:
        return None
    completed, total, percentage = progress
    filled = round(width * percentage / 100)
    bar = "█" * filled + "░" * (width - filled)
    eta = _format_eta(snapshot)
    eta_text = f"  ETA {eta}" if eta else ""
    if not re.search(r"Downloaded\s+\d+\s+of\s+\d+", snapshot.get("status", ""), re.I):
        return f"[{bar}]  {percentage}%{eta_text}"
    return f"[{bar}]  {completed}/{total} tracks  {percentage}%{eta_text}"

def _find_zip_download_button(page: Any) -> Any | None:
    """Find the unique visible Download ZIP link or button inside the active modal."""
    modal = page.locator(".modal.show")
    if not modal.count() or not modal.first.is_visible():
        return None

    # Spotisaver currently renders the final action as an anchor inside
    # .zip-ready-card, not as a button. Prefer its accessible link semantics.
    try:
        links = modal.first.get_by_role("link", name=re.compile(r"^\\s*Download ZIP\\s*$", re.I))
        count = links.count()
        if count > 1:
            raise RuntimeError(f"Found {count} matching Download ZIP links in the active modal.")
        if count == 1:
            candidate = links.first
            href = candidate.get_attribute("href")
            disabled = (candidate.get_attribute("aria-disabled") or "").lower() == "true"
            if candidate.is_visible() and href and not disabled:
                return candidate
            return None
    except RuntimeError:
        raise
    except Exception:
        pass

    # Fall back to the exact class observed in the supplied ready-card markup.
    try:
        links = modal.first.locator(".zip-ready-card a.zrc-cta")
        matches = []
        for index in range(links.count()):
            candidate = links.nth(index)
            try:
                label = re.sub(r"\\s+", " ", candidate.inner_text(timeout=2_000)).strip()
                href = candidate.get_attribute("href")
                disabled = (candidate.get_attribute("aria-disabled") or "").lower() == "true"
                if re.fullmatch(r"Download ZIP", label, re.I) and href and not disabled:
                    matches.append(candidate)
            except Exception:
                continue
        if len(matches) > 1:
            raise RuntimeError(f"Found {len(matches)} matching Download ZIP links in the active modal.")
        if len(matches) == 1:
            candidate = matches[0]
            return candidate if candidate.is_visible() else None
    except RuntimeError:
        raise
    except Exception:
        # Older page versions and test doubles may not expose the ready-card
        # selector. Continue to the semantic button fallback in that case.
        pass

    # Retain compatibility with a site version that renders a real button.
    try:
        buttons = modal.first.get_by_role("button", name=re.compile(r"^\\s*Download ZIP\\s*$", re.I))
        count = buttons.count()
        if count > 1:
            raise RuntimeError(f"Found {count} matching Download ZIP buttons in the active modal.")
        if count == 1:
            candidate = buttons.first
            return candidate if candidate.is_visible() and candidate.is_enabled() else None
    except RuntimeError:
        raise
    except Exception:
        pass

    buttons = modal.first.locator("button")
    matches = []
    for index in range(buttons.count()):
        candidate = buttons.nth(index)
        try:
            label = re.sub(r"\\s+", " ", candidate.inner_text(timeout=2_000)).strip()
            if re.fullmatch(r"Download ZIP", label, re.I):
                matches.append(candidate)
        except Exception:
            continue
    if len(matches) > 1:
        raise RuntimeError(f"Found {len(matches)} matching Download ZIP buttons in the active modal.")
    if not matches:
        return None
    candidate = matches[0]
    return candidate if candidate.is_visible() and candidate.is_enabled() else None

def _queue_retry_seconds(snapshot: dict[str, str]) -> int | None:
    """Extract a retry delay stated in the visible queue notice."""
    text = " ".join((snapshot.get("status", ""), snapshot.get("log", "")))
    if not re.search(r"all download slots are busy|slots are busy", text, re.I):
        return None
    match = re.search(
        r"try again in\s+(\d+)\s*(sec(?:ond)?s?|min(?:ute)?s?)",
        text,
        re.I,
    )
    if not match:
        return None
    amount = int(match.group(1))
    return amount * 60 if match.group(2).lower().startswith("min") else amount


def _download_failure(snapshot: dict[str, str]) -> str | None:
    """Return an explicit failure reported by the modal, excluding queue notices."""
    failed_badge = snapshot.get("failed", "").strip()
    if failed_badge:
        return failed_badge
    text = " ".join((snapshot.get("status", ""), snapshot.get("log", "")))
    if re.search(
        r"download failed|failed to download|error downloading|"
        r"something went wrong|unable to download|could not download",
        text,
        re.I,
    ):
        return text[:500]
    return None


def _download_state(snapshot: dict[str, str]) -> str:
    """Classify visible modal evidence, keeping the initial playlist status provisional."""
    if _download_failure(snapshot):
        return "failed"

    text = " ".join((snapshot.get("status", ""), snapshot.get("log", "")))
    if re.search(r"all download slots are busy|slots are busy", text, re.I):
        return "rejected"

    progress = _parse_track_progress(snapshot)
    if progress is not None and (progress[0] > 0 or progress[2] > 0):
        return "accepted"

    if re.search(r"\bDownloading\s+playlist\b", text, re.I):
        return "pending"

    if re.search(
        r"download\s+slot\s+(?:acquired|reserved|assigned)|"
        r"processing\s+(?:the\s+)?(?:playlist|track)|"
        r"downloading\s+(?:track|audio|file)|"
        r"creating\s+ZIP\s+archive|ZIP\s+archive\s+created",
        text,
        re.I,
    ):
        return "accepted"

    return "unconfirmed"


def _wait_for_cdp_download_completion(
    page: Any,
    transfer_state: dict[str, Any],
    *,
    inactivity_timeout_seconds: float = 120,
    heartbeat_interval_seconds: float = 15,
) -> None:
    """Wait while the matching Chromium download is making measurable progress."""
    last_heartbeat = time.monotonic()
    while True:
        state = transfer_state.get("state")
        received = int(transfer_state.get("received_bytes", 0) or 0)
        total = transfer_state.get("total_bytes")
        last_progress = float(transfer_state.get("last_progress_at", last_heartbeat))
        now = time.monotonic()
        inactive_for = max(0.0, now - last_progress)
        total_text = _format_bytes(int(total)) if total else "unknown"

        if state == "completed":
            return
        if state == "canceled":
            raise RuntimeError(
                "Chromium canceled the ZIP transfer after receiving "
                f"{_format_bytes(received)} of {total_text}."
            )
        if inactive_for >= inactivity_timeout_seconds:
            raise RuntimeError(
                "Chromium ZIP transfer made no measurable progress for "
                f"{inactive_for:.0f} seconds. Received {_format_bytes(received)} "
                f"of {total_text}."
            )

        if now - last_heartbeat >= heartbeat_interval_seconds:
            _log(
                "Chromium ZIP transfer still active: "
                f"{_format_bytes(received)} of {total_text}; "
                f"no byte progress for {inactive_for:.0f}s."
            )
            last_heartbeat = now
        page.wait_for_timeout(250)


def _wait_for_download_file(
    page: Any,
    destination: Path,
    *,
    timeout_seconds: float = 30,
    stable_checks_required: int = 2,
) -> None:
    """Wait independently for Chromium's completed file to become non-empty and stable."""
    deadline = time.monotonic() + timeout_seconds
    previous_size = -1
    stable_checks = 0
    while time.monotonic() < deadline:
        if destination.is_file():
            size_now = destination.stat().st_size
            if size_now > 0 and size_now == previous_size:
                stable_checks += 1
                if stable_checks >= stable_checks_required:
                    return
            else:
                stable_checks = 0
            previous_size = size_now
        page.wait_for_timeout(250)
    raise RuntimeError(
        "Chromium reported ZIP transfer completion, but its download file did not "
        f"become non-empty and stable within {timeout_seconds:.0f} seconds: {destination}"
    )


def _download_click(
    page: Any,
    locator: Any,
    target: Path,
    *,
    queue_retry_wait_ms: int = 25_000,
    queue_reload_after_retries: int = 5,
    slot_confirmation_wait_ms: int = 5_000,
    retry_locator: Any | None = None,
    zip_download_retries: int = 0,
) -> Path:
    """Submit a visible download request and retry only explicit queue rejections."""
    started = time.monotonic()
    download_events: list[Any] = []
    last_snapshot: dict[str, str] | None = None
    last_heartbeat = started
    queue_started: float | None = None
    pending_started: float | None = None
    slot_acquired = False
    attempt = 1
    consecutive_rejections = 0
    expected_album_url = getattr(page, "url", None)
    zip_button_clicked = False
    last_phase = ""
    cdp = None
    cdp_available = False
    cdp_download_guid: str | None = None
    cdp_browser_context_id: str | None = None
    cdp_download_started = False
    cdp_progress_seen = False
    cdp_transfer_state: dict[str, Any] = {
        "state": "pending",
        "received_bytes": 0,
        "total_bytes": None,
        "last_progress_at": time.monotonic(),
    }
    progress_reporter = globals().get("_ACTIVE_PROGRESS_REPORTER")
    if progress_reporter is None:
        progress_reporter = _ProgressReporter()
        globals()["_ACTIVE_PROGRESS_REPORTER"] = progress_reporter
    report_stage("Starting download...", "info")
    _log(f"Preparing browser download; target directory: {target}")
    page.on("download", lambda download: download_events.append(download))
    _log("Registered browser download listener before clicking.")
    _log(f"Issuing Spotisaver download attempt {attempt}.")
    try:
        locator.click()
    except Exception as exc:
        _log(f"CLICK FAILED: {type(exc).__name__}: {exc}", started)
        raise

    progress_reporter.start_queue_wait()
    _log(
        "Click call returned successfully. Monitoring Spotisaver's queue and waiting "
        "without a fixed download-event timeout.",
        started,
    )
    try:
        while not download_events:
            if page.is_closed():
                raise RuntimeError(
                    "Spotisaver page closed before a browser download event arrived. "
                    f"Last modal state: {(last_snapshot or {})!r}"
                )

            try:
                snapshot = _read_download_modal(page)
            except Exception as exc:
                if page.is_closed():
                    raise RuntimeError(
                        "Spotisaver page closed while waiting for the download event."
                    ) from exc
                _log(f"Could not read download modal yet: {type(exc).__name__}: {exc}", started)
                snapshot = {}

            state = _download_state(snapshot)
            now = time.monotonic()
            if state == "pending":
                if pending_started is None:
                    pending_started = now
                    _log(
                        f"Spotisaver showed 'Downloading playlist' during attempt {attempt}; "
                        f"waiting {slot_confirmation_wait_ms / 1000:.1f}s for the queue check to settle.",
                        started,
                    )
                if now - pending_started >= slot_confirmation_wait_ms / 1000:
                    state = "accepted"
            else:
                pending_started = None
            queue_busy = state == "rejected"

            progress_reporter.update_queue_wait()
            if queue_busy:
                if queue_started is None:
                    queue_started = now
                    stated_delay = _queue_retry_seconds(snapshot)
                    delay_text = f" Website retry instruction: {stated_delay}s." if stated_delay else ""
                    _log(
                        f"Spotisaver rejected attempt {attempt}: all download slots are busy."
                        f"{delay_text} Will close the queue modal and retry after "
                        f"{queue_retry_wait_ms / 1000:.0f}s if the rejection remains active.",
                        started,
                    )
                elif now - queue_started >= queue_retry_wait_ms / 1000:
                    # Re-read immediately before acting. The queue may have cleared
                    # between the previous poll and the retry deadline.
                    snapshot = _read_download_modal(page)
                    queue_text = " ".join((snapshot.get("status", ""), snapshot.get("log", "")))
                    queue_busy = bool(re.search(r"all download slots are busy|slots are busy", queue_text, re.I))
                    if queue_busy and not download_events:
                        if consecutive_rejections >= queue_reload_after_retries:
                            _log(f"{consecutive_rejections} consecutive queue retries were rejected. Reloading the complete album page.", started)
                            report_stage("Queue still busy. Reloading album page...", "warning")
                            page.reload(wait_until="domcontentloaded", timeout=60_000)
                            if page.is_closed():
                                raise RuntimeError("Spotisaver page closed during the queue recovery reload.")
                            if expected_album_url and page.url.rstrip("/") != expected_album_url.rstrip("/"):
                                raise RuntimeError(f"Spotisaver navigated to an unexpected URL during queue recovery: {page.url!r}.")
                            page.locator("body").wait_for(state="visible", timeout=30_000)
                            retry_button = _find_album_download(page)
                            button_deadline = time.monotonic() + 120
                            while retry_button is None and time.monotonic() < button_deadline:
                                if page.is_closed():
                                    raise RuntimeError("Spotisaver page closed while waiting for the album button after reload.")
                                page.wait_for_timeout(1_000)
                                retry_button = _find_album_download(page)
                            if retry_button is None or not retry_button.is_visible() or not retry_button.is_enabled():
                                _log_selector_state(page, "#downloadAllBtn")
                                raise RuntimeError("Spotisaver album page reloaded, but the verified download button did not become available.")
                            consecutive_rejections = 0
                            attempt += 1
                            _log(f"Album page reloaded successfully. Submitting attempt {attempt}.", started)
                            retry_button.click()
                            queue_started = None
                            pending_started = None
                            last_snapshot = None
                            last_heartbeat = time.monotonic()
                            continue

                        _log(
                            f"Queue rejection is still active after {queue_retry_wait_ms / 1000:.0f}s. "
                            "Closing the visible modal before retrying.",
                            started,
                        )
                        close_button = page.locator('.modal.show button[aria-label="Close"]')
                        if not close_button.count() or not close_button.first.is_visible():
                            raise RuntimeError(
                                "Spotisaver queue retry is required, but the visible modal Close "
                                f"button was not found. Last modal state: {snapshot!r}"
                            )
                        close_button.first.click()
                        _log("Clicked the modal Close button. Waiting for the modal to disappear.", started)

                        modal = page.locator(".modal.show")
                        modal_deadline = time.monotonic() + 10
                        while modal.count() and modal.first.is_visible():
                            if page.is_closed():
                                raise RuntimeError("Spotisaver page closed while closing the queue modal.")
                            if time.monotonic() >= modal_deadline:
                                raise RuntimeError(
                                    "Spotisaver queue modal did not close after clicking Close. "
                                    f"Last modal state: {snapshot!r}"
                                )
                            page.wait_for_timeout(250)

                        _log("Confirmed that the queue modal is closed.", started)
                        if retry_locator is None:
                            retry_button = _find_album_download(page)
                            button_description = "verified 'Download entire playlist' button"
                            button_deadline = time.monotonic() + 10
                            while retry_button is None and time.monotonic() < button_deadline:
                                if page.is_closed():
                                    raise RuntimeError("Spotisaver page closed before the album button could be retried.")
                                page.wait_for_timeout(500)
                                retry_button = _find_album_download(page)
                        else:
                            retry_button = retry_locator
                            button_description = "original visible download control"
                            button_deadline = time.monotonic() + 10
                            while (
                                (not retry_button.is_visible() or not retry_button.is_enabled())
                                and time.monotonic() < button_deadline
                            ):
                                if page.is_closed():
                                    raise RuntimeError("Spotisaver page closed before the download control could be retried.")
                                page.wait_for_timeout(500)
                        if retry_button is None or not retry_button.is_visible() or not retry_button.is_enabled():
                            _log_selector_state(page, "#downloadAllBtn")
                            raise RuntimeError(
                                f"Spotisaver queue modal closed, but the {button_description} "
                                "did not become available."
                            )

                        consecutive_rejections += 1
                        attempt += 1
                        _log(f"Submitting Spotisaver download attempt {attempt}; {consecutive_rejections}/{queue_reload_after_retries} consecutive retries have been rejected.", started)
                        retry_button.click()
                        _log(
                            f"Attempt {attempt} click returned. Monitoring for another queue "
                            "rejection or the browser download event.",
                            started,
                        )
                        queue_started = None
                        pending_started = None
                        last_snapshot = None
                        last_heartbeat = time.monotonic()
                        continue
                # A cleared rejection ends the retry timer, but does not prove
                # that the site accepted the request. Keep monitoring until there
                # is positive processing evidence.
            elif queue_started is not None:
                progress_reporter.finish_queue_wait()
                _log(
                    f"Spotisaver queue notice cleared during attempt {attempt}; "
                    "processing state remains unconfirmed until positive evidence appears.",
                    started,
                )
                queue_started = None

            if snapshot:
                if state == "accepted" and not slot_acquired:
                    if progress_reporter.queue_wait_started is not None:
                        progress_reporter.finish_queue_wait()
                    report_stage("Download slot acquired.", "success")
                    slot_acquired = True
                    _log(
                        f"Spotisaver processing positively confirmed during attempt {attempt}.",
                        started,
                    )
                status = snapshot.get("status", "")
                combined_status = " ".join((status, snapshot.get("log", "")))
                if re.search(r"creating ZIP archive", combined_status, re.I):
                    phase = "creating ZIP archive"
                elif re.search(r"ZIP archive created", combined_status, re.I):
                    phase = "ZIP archive ready"
                elif state == "accepted" and _parse_track_progress(snapshot) is not None:
                    phase = "downloading playlist tracks"
                else:
                    phase = ""
                if phase and phase != last_phase:
                    if phase == "creating ZIP archive":
                        report_stage("Preparing archive...", "info")
                    elif phase == "ZIP archive ready":
                        progress_reporter.update_task("Preparing archive", 100, 100)
                        report_stage("Archive ready. Downloading...", "success")
                    elif phase == "downloading playlist tracks":
                        report_stage("Downloading...", "info")
                    _log(f"Spotisaver phase: {phase}.", started)
                    last_phase = phase
                if not queue_busy:
                    if phase == "creating ZIP archive":
                        archive_progress = _parse_track_progress(snapshot)
                        if archive_progress is not None:
                            progress_reporter.update_task("Preparing archive", archive_progress[2], 100)
                    elif phase != "ZIP archive ready":
                        progress_reporter.update(snapshot, started)
                last_snapshot = snapshot

            failure = _download_failure(snapshot)
            if failure:
                raise RuntimeError(f"Spotisaver reported a download failure: {failure}")

            if (
                not zip_button_clicked
                and re.search(r"ZIP archive created", " ".join((snapshot.get("status", ""), snapshot.get("log", ""))), re.I)
            ):
                progress_reporter.finish()
                try:
                    zip_button = _find_zip_download_button(page)
                except RuntimeError as exc:
                    _log(f"ZIP button discovery failed: {exc}", started)
                    _log(f"Last modal snapshot: {snapshot!r}", started)
                    raise
                if zip_button is None:
                    _log("ZIP archive is ready, but no unique visible enabled 'Download ZIP' button was found.", started)
                    _log(f"Last modal snapshot: {snapshot!r}", started)
                    try:
                        _log_visible_download_controls(page)
                    except Exception as diagnostic_error:
                        _log(f"Could not inventory visible controls: {diagnostic_error}", started)
                    raise RuntimeError(
                        "Spotisaver created the ZIP archive, but its visible enabled Download ZIP button "
                        "could not be identified. Please provide the live modal button HTML and the "
                        f"visible-control diagnostics. Modal: {snapshot!r}"
                    )
                _log("ZIP archive is ready. Clicking the verified Download ZIP button exactly once.", started)
                try:
                    cdp = page.context.browser.new_browser_cdp_session()
                    target_infos = cdp.send("Target.getTargets").get("targetInfos", [])
                    page_target = next(
                        (
                            info for info in target_infos
                            if info.get("type") == "page" and info.get("url") == page.url
                        ),
                        None,
                    )
                    browser_context_id = page_target.get("browserContextId") if page_target else None
                    if not browser_context_id:
                        raise RuntimeError("Could not identify the Chromium browser context for the Spotisaver page.")
                    cdp_browser_context_id = browser_context_id
                    cdp.send("Browser.setDownloadBehavior", {
                        "behavior": "allow",
                        "downloadPath": str(target.resolve()),
                        "eventsEnabled": True,
                        "browserContextId": browser_context_id,
                    })
                    cdp_available = True

                    def on_download_will_begin(event: dict[str, Any]) -> None:
                        nonlocal cdp_download_guid
                        if not cdp_download_started:
                            return
                        if cdp_download_guid is None:
                            cdp_download_guid = str(event.get("guid", "")) or None
                            cdp_transfer_state["last_progress_at"] = time.monotonic()
                            _log(f"Chromium download started: {event.get('suggestedFilename', '')!r}.", started)

                    def on_download_progress(event: dict[str, Any]) -> None:
                        nonlocal cdp_progress_seen
                        if not cdp_download_started or not cdp_download_guid:
                            return
                        if str(event.get("guid", "")) != cdp_download_guid:
                            return
                        cdp_progress_seen = True
                        received = int(event.get("receivedBytes", 0) or 0)
                        total_value = event.get("totalBytes")
                        try:
                            total_number = float(total_value)
                            total = int(total_number) if total_number > 0 else None
                        except (TypeError, ValueError, OverflowError):
                            total = None
                        previous_received = int(cdp_transfer_state.get("received_bytes", 0) or 0)
                        if received > previous_received:
                            cdp_transfer_state["last_progress_at"] = time.monotonic()
                        cdp_transfer_state["received_bytes"] = received
                        cdp_transfer_state["total_bytes"] = total
                        event_state = event.get("state")
                        if event_state in {"completed", "canceled"}:
                            cdp_transfer_state["state"] = event_state
                        if event_state == "completed":
                            progress_reporter.finish_transfer(received, total)
                            progress_reporter.finish()
                            report_stage("ZIP transfer complete. Validating archive...", "success")
                        elif event_state == "canceled":
                            _log(
                                "Chromium reported that the ZIP transfer was canceled after "
                                f"{_format_bytes(received)} of "
                                f"{_format_bytes(total) if total else 'unknown size'}.",
                                started,
                            )
                        else:
                            progress_reporter.update_transfer(received, total)

                    cdp.on("Browser.downloadWillBegin", on_download_will_begin)
                    cdp.on("Browser.downloadProgress", on_download_progress)
                    _log("Chromium DevTools download progress events enabled.", started)
                except Exception as exc:
                    if cdp is not None:
                        try:
                            cdp.detach()
                        except Exception:
                            pass
                    cdp = None
                    cdp_available = False
                    _log(f"Chromium download progress events unavailable: {type(exc).__name__}: {exc}", started)
                cdp_download_started = True
                if cdp_available:
                    report_stage("Downloading ZIP...", "info")
                else:
                    report_stage("ZIP transfer progress unavailable. Waiting for browser download...", "muted")
                try:
                    zip_button.click()
                except Exception as exc:
                    _log(f"Download ZIP button click failed: {type(exc).__name__}: {exc}", started)
                    if cdp is not None:
                        try:
                            cdp.detach()
                        except Exception:
                            pass
                    raise
                zip_button_clicked = True
                last_phase = "ZIP download requested"
                _log("Download ZIP click returned. Waiting for the browser download event.", started)

            now = time.monotonic()
            if now - last_heartbeat >= 15:
                status = snapshot.get("status", "") if snapshot else ""
                summary = f" Current status: {status[:160]!r}." if status else ""
                _log(
                    f"Still waiting for Spotisaver's browser download event "
                    f"({now - started:.0f}s elapsed).{summary}",
                    started,
                )
                last_heartbeat = now
            page.wait_for_timeout(1_000)

        if progress_reporter.queue_wait_started is not None:
            progress_reporter.finish_queue_wait()
        progress_reporter.finish()
        _log(f"Browser download event received during attempt {attempt}.", started)
        download = download_events[0]
        suggested = Path(download.suggested_filename).name
        destination = target / suggested
        _log(f"Website suggested filename: {suggested!r}")
    except BaseException:
        if cdp is not None:
            try:
                cdp.detach()
            except Exception:
                pass
        raise

    try:
        if cdp_available and cdp_download_guid is not None and zip_button_clicked:
            transfer_attempt = 1
            while True:
                _log(
                    f"Waiting for Chromium ZIP transfer attempt {transfer_attempt} "
                    "with a 120-second byte-progress inactivity timeout.",
                    started,
                )
                try:
                    _wait_for_cdp_download_completion(page, cdp_transfer_state)
                except RuntimeError as exc:
                    if cdp_transfer_state.get("state") != "canceled":
                        raise
                    received = int(cdp_transfer_state.get("received_bytes", 0) or 0)
                    total = int(cdp_transfer_state.get("total_bytes", 0) or 0)
                    _log(
                        f"ZIP transfer attempt {transfer_attempt} canceled after "
                        f"{_format_bytes(received)} of {_format_bytes(total)}; "
                        f"configured retries={zip_download_retries}.",
                        started,
                    )
                    if transfer_attempt > zip_download_retries:
                        total_text = _format_bytes(total) if total else "unknown size"
                        raise RuntimeError(
                            "Chromium canceled the ZIP transfer after "
                            f"{_format_bytes(received)} of {total_text}; "
                            f"exhausted {zip_download_retries} configured retries."
                        ) from exc
                    if page.is_closed():
                        raise RuntimeError(
                            "Spotisaver page closed before the ZIP download could be retried."
                        ) from exc
                    retry_button = _find_zip_download_button(page)
                    if retry_button is None or not retry_button.is_visible() or not retry_button.is_enabled():
                        _log_visible_download_controls(page)
                        raise RuntimeError(
                            "Chromium canceled the ZIP transfer, but Spotisaver no longer exposes "
                            "a visible enabled Download ZIP control. The playlist will not be restarted."
                        ) from exc

                    retry_number = transfer_attempt
                    delay_seconds = min(5 * (2 ** (retry_number - 1)), 30)
                    report_stage(
                        f"ZIP transfer interrupted. Retrying existing archive "
                        f"({retry_number}/{zip_download_retries}) in {delay_seconds}s...",
                        "warning",
                    )
                    _log(
                        f"Waiting {delay_seconds}s before ZIP retry {retry_number}/"
                        f"{zip_download_retries}; playlist processing will not be repeated.",
                        started,
                    )
                    page.wait_for_timeout(delay_seconds * 1000)

                    next_attempt = transfer_attempt + 1
                    attempt_dir = target / f".zip-download-attempt-{next_attempt}"
                    attempt_dir.mkdir(parents=True, exist_ok=True)
                    cdp.send("Browser.setDownloadBehavior", {
                        "behavior": "allow",
                        "downloadPath": str(attempt_dir.resolve()),
                        "eventsEnabled": True,
                        "browserContextId": cdp_browser_context_id,
                    })
                    cdp_download_guid = None
                    cdp_transfer_state.update({
                        "state": "pending",
                        "received_bytes": 0,
                        "total_bytes": None,
                        "last_progress_at": time.monotonic(),
                    })
                    event_index = len(download_events)
                    transfer_attempt = next_attempt
                    _log(
                        f"Retrying the existing ZIP archive, attempt {transfer_attempt}; "
                        "clicking the verified Download ZIP control.",
                        started,
                    )
                    retry_button.click()
                    while len(download_events) <= event_index:
                        if page.is_closed():
                            raise RuntimeError(
                                "Spotisaver page closed before the ZIP retry download event arrived."
                            )
                        page.wait_for_timeout(250)
                    download = download_events[-1]
                    suggested = Path(download.suggested_filename).name
                    destination = attempt_dir / suggested
                    _log(
                        f"ZIP retry {transfer_attempt} browser event received: {suggested!r}.",
                        started,
                    )
                    continue

                _log(
                    f"Chromium reported ZIP transfer attempt {transfer_attempt} complete. "
                    f"Waiting up to 30 seconds for the file to become non-empty and stable: {destination}",
                    started,
                )
                _wait_for_download_file(page, destination, timeout_seconds=30)
                if transfer_attempt > 1:
                    final_destination = target / destination.name
                    destination.replace(final_destination)
                    destination = final_destination
                    _log(f"Completed retry archive moved into the download directory: {destination}", started)
                break
        elif cdp_available and cdp_download_guid is not None:
            _wait_for_cdp_download_completion(page, cdp_transfer_state)
            _wait_for_download_file(page, destination, timeout_seconds=30)
        else:
            _log(f"Saving browser download through Playwright to: {destination}")
            try:
                download.save_as(str(destination))
            except Exception as exc:
                _log(f"SAVE FAILED for {destination}: {type(exc).__name__}: {exc}", started)
                raise
    finally:
        if cdp is not None:
            try:
                cdp.detach()
            except Exception:
                pass
    if cdp_available and not cdp_progress_seen:
        report_stage("ZIP downloaded. Chromium did not expose transfer progress.", "muted")
    if not destination.is_file():
        raise RuntimeError(f"Browser download did not create the expected file: {destination}")
    size = destination.stat().st_size
    _log(f"Saved file size: {size} bytes; elapsed download workflow: {time.monotonic() - started:.1f}s.")
    if size == 0:
        raise RuntimeError(f"Spotisaver produced an empty download: {suggested}")
    _log(f"Download validated successfully: {destination}", started)
    return destination

def _find_album_download(page: Any) -> Any | None:
    """Find Spotisaver's actual full-playlist button, never the scroll control."""
    direct = page.locator("#downloadAllBtn")
    if not direct.count():
        return None
    candidate = direct.first
    if not candidate.is_visible() or not candidate.is_enabled():
        return None
    label = candidate.inner_text(timeout=3_000).strip()
    if re.search(r"download\s+entire\s+playlist", label, re.I):
        return candidate
    return None


def _wait_for_album_download(
    page: Any,
    *,
    timeout_ms: int = 120_000,
    poll_interval_ms: int = 1_000,
) -> Any | None:
    """Poll for the real album download button until it is ready or time expires."""
    started = time.monotonic()
    next_status = 10.0
    _log(
        f"Polling for visible, enabled #downloadAllBtn every "
        f"{poll_interval_ms / 1000:.1f}s (timeout {timeout_ms / 1000:.0f}s)..."
    )
    while True:
        candidate = _find_album_download(page)
        if candidate is not None:
            elapsed = time.monotonic() - started
            _log(f"Album download button is ready after {elapsed:.1f}s.")
            return candidate

        elapsed = time.monotonic() - started
        remaining_ms = timeout_ms - int(elapsed * 1000)
        if remaining_ms <= 0:
            _log(f"Album download button did not become ready within {timeout_ms / 1000:.0f}s.")
            return None

        if elapsed >= next_status:
            _log(f"Still waiting for #downloadAllBtn ({elapsed:.0f}s elapsed).")
            next_status += 10.0

        page.wait_for_timeout(min(poll_interval_ms, remaining_ms))


def _log_page_snapshot(page: Any) -> None:
    """Capture useful page context when the expected download control never appears."""
    try:
        _log(f"Page title: {page.title()!r}")
    except Exception as exc:
        _log(f"Could not read page title: {type(exc).__name__}: {exc}")
    try:
        body = page.locator("body").inner_text(timeout=3_000)
        preview = re.sub(r"\s+", " ", body).strip()[:1_200]
        _log(f"Page text preview: {preview!r}")
    except Exception as exc:
        _log(f"Could not read page text: {type(exc).__name__}: {exc}")


def _find_playlist_navigation(page: Any) -> Any | None:
    """Find the intermediate button that only scrolls to the action area."""
    locator = page.locator("button.btn-playlist-download")
    if not locator.count():
        return None
    candidate = locator.first
    if not candidate.is_visible():
        return None
    label = candidate.inner_text(timeout=3_000).strip()
    return candidate if re.search(r"download\s+playlist", label, re.I) else None


def _log_visible_download_controls(page: Any) -> None:
    """Print a compact diagnostic list of visible buttons and links."""
    controls = page.locator("button:visible, a:visible").evaluate_all(
        r"""elements => elements.slice(0, 30).map(element => ({
            tag: element.tagName.toLowerCase(),
            text: (element.innerText || element.textContent || "").trim().replace(/\s+/g, " ").slice(0, 100),
            id: element.id || "",
            title: element.getAttribute("title") || "",
            aria: element.getAttribute("aria-label") || "",
            className: typeof element.className === "string" ? element.className : "",
            href: element.getAttribute("href") || "",
            download: element.getAttribute("download") || ""
        }))"""
    )
    if not controls:
        _log("No visible buttons or links were found.")
        return
    _log(f"Visible page controls (showing {len(controls)} maximum 30):")
    for item in controls:
        details = ", ".join(f"{key}={value!r}" for key, value in item.items() if value)
        _log(f"  <{item['tag']}> {details}")


def _find_track_download(page: Any, title: str) -> Any | None:
    text_locator = page.get_by_text(title, exact=True).first
    if not text_locator.count():
        text_locator = page.get_by_text(title, exact=False).first
    if not text_locator.count():
        return None
    current = text_locator
    for _ in range(6):
        buttons = current.get_by_role("button", name=re.compile(r"download", re.I))
        for index in range(buttons.count()):
            candidate = buttons.nth(index)
            if candidate.is_visible():
                return candidate
        current = current.locator("xpath=..")
    return None


def download_from_spotisaver(
    plan: dict,
    destination: Path,
    *,
    timeout_ms: int = 120_000,
    show_browser: bool = False,
    mute_browser_audio: bool = True,
    queue_retry_interval_seconds: int = 25,
    queue_reload_after_retries: int = 5,
    zip_download_retries: int = 3,
) -> list[Path]:
    """Download one album through the normal visible website interface."""
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is not installed. Run py -m pip install -e . and "
            "py -m playwright install chromium."
        ) from exc

    workflow_started = time.monotonic()
    stage = "initialization"
    destination.mkdir(parents=True, exist_ok=True)
    album_id = plan["spotify_album_url"].rsplit("/", 1)[-1]
    if not re.fullmatch(r"[A-Za-z0-9]{22}", album_id):
        raise RuntimeError("The Spotify album ID from TKKGData is invalid.")
    url = SPOTISAVER_ALBUM_URL.format(album_id=album_id)
    _log(f"Workflow started for {plan.get('spotify_album_title', 'unknown album')!r}.", workflow_started)
    _log(f"Destination directory: {destination}", workflow_started)
    report_stage("Opening browser...", "info")
    visibility = "visible" if show_browser else "headless"
    _log(
        f"Launching {visibility} Chromium for {url}; browser audio muted={mute_browser_audio}.",
        workflow_started,
    )

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**_browser_launch_options(
                show_browser=show_browser,
                mute_browser_audio=mute_browser_audio,
            ))
            report_stage("Browser opened.", "success")
            _log(f"{visibility.capitalize()} Chromium launched successfully.", workflow_started)
            page = browser.new_page(accept_downloads=True)
            try:
                stage = "page navigation"
                _log("Navigating to album page (wait_until=domcontentloaded)...", workflow_started)
                response = page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                status = getattr(response, "status", None)
                _log(f"Navigation completed; HTTP status={status!r}.", workflow_started)
                stage = "document visibility"
                page.locator("body").wait_for(state="visible", timeout=30_000)
                _log("Document body is visible.", workflow_started)

                stage = "album download button polling"
                _log_selector_state(page, "#downloadAllBtn")
                album_download = _wait_for_album_download(
                    page,
                    timeout_ms=timeout_ms,
                    poll_interval_ms=1_000,
                )

                if album_download is None:
                    stage = "download control diagnostics"
                    _log(
                        "The full-playlist button did not appear during polling. "
                        "Capturing page state before trying the site's scroll control.",
                        workflow_started,
                    )
                    _log_selector_state(page, "#downloadAllBtn")
                    _log_selector_state(page, "#downloadAllBtnLabel")
                    _log_page_snapshot(page)
                    _log_visible_download_controls(page)

                    navigation = _find_playlist_navigation(page)
                    if navigation is not None:
                        nav_label = navigation.inner_text(timeout=3_000).strip()
                        _log(
                            f"Clicking intermediate navigation control {nav_label!r}; "
                            "this is only used after the normal polling period expires.",
                            workflow_started,
                        )
                        navigation.click()
                        _log("Intermediate navigation click returned; polling for the actual button for 15s.", workflow_started)
                        album_download = _wait_for_album_download(
                            page,
                            timeout_ms=15_000,
                            poll_interval_ms=1_000,
                        )
                    else:
                        _log("No usable intermediate navigation control was found.", workflow_started)

                if album_download is not None:
                    _log(
                        "The verified #downloadAllBtn control is ready. "
                        "Clicking directly without scrolling.",
                        workflow_started,
                    )

                if album_download is not None:
                    label = album_download.inner_text(timeout=3_000).strip()
                    _log(f"Selected album download control: {label!r}.", workflow_started)
                    stage = "album download click and browser event"
                    result = _download_click(
                        page, album_download, destination,
                        queue_retry_wait_ms=queue_retry_interval_seconds * 1000,
                        queue_reload_after_retries=queue_reload_after_retries,
                        zip_download_retries=zip_download_retries,
                    )
                    _log(f"Album download workflow completed: {result.name}", workflow_started)
                    return [result]

                stage = "download control diagnostics"
                _log(
                    "No verified album download button was found. Collecting visible control "
                    "inventory before individual track fallback.",
                    workflow_started,
                )
                _log_visible_download_controls(page)
                _log("Starting sequential individual-track fallback.", workflow_started)
                files: list[Path] = []
                for index, track in enumerate(plan["tracks"], start=1):
                    number = track["track_number"]
                    title = track["spotify_title"]
                    stage = f"track {number} control discovery"
                    _log(f"Track fallback {index}/{len(plan['tracks'])}: locating {title!r}.", workflow_started)
                    button = _find_track_download(page, title)
                    if button is None:
                        raise RuntimeError(
                            f"Could not locate the normal Download control for track "
                            f"{number}/{plan['track_count']} ({title})."
                        )
                    _log(f"Found visible Download control for track {number}: {title!r}.", workflow_started)
                    stage = f"track {number} download"
                    files.append(_download_click(page, button, destination, retry_locator=button))
                    _log(f"Track {number}/{len(plan['tracks'])} saved: {files[-1].name}", workflow_started)
                _log(f"All {len(files)} individual track downloads completed.", workflow_started)
                return files
            finally:
                _log("Closing Chromium browser.", workflow_started)
                browser.close()
    except PlaywrightTimeoutError as exc:
        _log(
            f"FAILED during {stage}: Playwright timeout after "
            f"{time.monotonic() - workflow_started:.1f}s: {exc}",
            workflow_started,
        )
        _log(traceback.format_exc())
        raise RuntimeError(
            f"Spotisaver timed out during {stage} after "
            f"{time.monotonic() - workflow_started:.1f}s: {exc}"
        ) from exc
    except RuntimeError as exc:
        _log(f"FAILED during {stage}: {type(exc).__name__}: {exc}", workflow_started)
        traceback.print_exc()
        raise
    except Exception as exc:
        message = str(exc)
        _log(
            f"FAILED during {stage}: {type(exc).__name__}: {message}",
            workflow_started,
        )
        traceback.print_exc()
        if any(term in message.lower() for term in ("captcha", "rate limit", "too many requests", "access denied")):
            raise RuntimeError(
                f"Spotisaver displayed an access or rate restriction during {stage}: {message}. "
                "The downloader stopped without attempting to bypass it."
            ) from exc
        raise RuntimeError(f"Spotisaver browser workflow failed during {stage}: {message}") from exc


def download_and_import(
    plan: dict,
    work_dir: Path,
    *,
    episode_number: int | None = None,
    episode_title: str | None = None,
    manifest_out: dict | None = None,
    show_browser: bool = False,
    mute_browser_audio: bool = True,
    queue_retry_interval_seconds: int = 25,
    queue_reload_after_retries: int = 5,
    zip_download_retries: int = 3,
) -> list[Path]:
    """Download, validate, and import an album while retaining per-run diagnostics."""
    global _ACTIVE_DIAGNOSTIC_LOGGER, _ACTIVE_PROGRESS_REPORTER
    logger = None
    log_path: Path | None = None
    try:
        logger, log_path = _create_diagnostic_logger(episode_number)
        _ACTIVE_DIAGNOSTIC_LOGGER = logger
        _ACTIVE_PROGRESS_REPORTER = _ProgressReporter()
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "spotisaver-log-path.txt").write_text(str(log_path), encoding="utf-8")
    except OSError as exc:
        print(f"Diagnostic log unavailable: {exc}", flush=True)
        _ACTIVE_DIAGNOSTIC_LOGGER = None
        _ACTIVE_PROGRESS_REPORTER = _ProgressReporter()

    try:
        downloads = work_dir / "spotisaver-downloads"
        downloads.mkdir(parents=True, exist_ok=True)
        files = download_from_spotisaver(
            plan,
            downloads,
            show_browser=show_browser,
            mute_browser_audio=mute_browser_audio,
            queue_retry_interval_seconds=queue_retry_interval_seconds,
            queue_reload_after_retries=queue_reload_after_retries,
            zip_download_retries=zip_download_retries,
        )
        if files and all(path.suffix.lower() == ".zip" for path in files):
            report_stage("Archive downloaded. Validating tracks...", "info")
        else:
            report_stage("Downloads complete. Validating tracks...", "info")
        tracks = import_audio_files(
            files,
            plan["tracks"],
            work_dir / "validated-tracks",
            manifest_out=manifest_out,
            episode_number=episode_number,
            episode_title=episode_title,
            album_title=plan.get("spotify_album_title"),
            progress_callback=report_progress,
        )
        report_stage(f"All {len(tracks)} tracks validated.", "success")
        return tracks
    except KeyboardInterrupt:
        _log("Download cancelled by user.")
        report_stage("Download cancelled.", "warning")
        raise
    except Exception as exc:
        _log(f"Run failed: {type(exc).__name__}: {exc}")
        if logger is not None:
            logger.exception("Spotisaver run failed")
        if log_path is not None:
            report_stage(f"Download failed: {type(exc).__name__}. Diagnostics: {log_path}", "error")
            raise RuntimeError(f"Spotisaver download failed. Diagnostic log: {log_path}") from exc
        report_stage(f"Download failed: {type(exc).__name__}.", "error")
        raise RuntimeError(f"Spotisaver download failed ({type(exc).__name__}).") from exc
    finally:
        finish_console_output()
        if logger is not None:
            for handler in list(logger.handlers):
                handler.flush()
                handler.close()
                logger.removeHandler(handler)
        _ACTIVE_DIAGNOSTIC_LOGGER = None
