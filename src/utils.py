"""Shared lightweight utilities for Dopamine Detox Club autopilot.

Handles:
- Structured logging (stdout, readable in GitHub Actions logs)
- Config & environment loading (never hardcodes secrets)
- Safe JSON persistence for /data state files
- Retry with exponential backoff for flaky external APIs
- US Eastern timezone helpers (EST/EDT aware)
- Optional Discord webhook notifications (no-op if unset)
"""

from __future__ import annotations

import functools
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, TypeVar
from zoneinfo import ZoneInfo

import requests
import yaml
from dotenv import load_dotenv

# Resolve repo root reliably regardless of working directory
ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config" / "settings.yaml"
DATA_DIR = ROOT_DIR / "data"
REPORTS_DIR = ROOT_DIR / "reports"
OUTPUT_DIR = ROOT_DIR / "output"
ASSETS_DIR = ROOT_DIR / "assets"

T = TypeVar("T")


def get_logger(name: str) -> logging.Logger:
    """Create a clean, timestamped stdout logger for GitHub Actions."""
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        formatter = logging.Formatter(
            fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        handler.setFormatter(formatter)
        logger.addHandler(handler)
        logger.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
    return logger


def load_config() -> dict[str, Any]:
    """Load .env (if present for local dev) and config/settings.yaml."""
    env_file = ROOT_DIR / ".env"
    if env_file.exists():
        load_dotenv(env_file)
    with CONFIG_PATH.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def ensure_dirs() -> None:
    """Ensure required state, report, and output directories exist."""
    for path in (DATA_DIR, REPORTS_DIR, OUTPUT_DIR):
        path.mkdir(parents=True, exist_ok=True)


def now_utc() -> datetime:
    """Current UTC datetime (timezone-aware)."""
    return datetime.now(timezone.utc)


def now_eastern(tz_name: str = "America/New_York") -> datetime:
    """Current US Eastern datetime (handles EST/EDT transitions cleanly)."""
    return now_utc().astimezone(ZoneInfo(tz_name))


def today_str(tz_name: str = "America/New_York") -> str:
    """YYYY-MM-DD in US Eastern time."""
    return now_eastern(tz_name).strftime("%Y-%m-%d")


def read_json(path: Path, default: Any = None) -> Any:
    """Read JSON safely, returning `default` if file is missing or corrupt."""
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (json.JSONDecodeError, OSError):
        return default


def write_json(path: Path, payload: Any) -> None:
    """Atomically write pretty-printed UTF-8 JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    tmp_path.replace(path)


def retry(
    attempts: int = 3,
    backoff_seconds: float = 2.0,
    exceptions: tuple[type[BaseException], ...] = (Exception,),
    logger: Optional[logging.Logger] = None,
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Decorator providing exponential-backoff retries for external calls."""

    def decorator(func: Callable[..., T]) -> Callable[..., T]:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> T:
            delay = backoff_seconds
            last_exc: Optional[BaseException] = None
            for attempt in range(1, attempts + 1):
                try:
                    return func(*args, **kwargs)
                except exceptions as exc:
                    last_exc = exc
                    if logger:
                        logger.warning(
                            "%s failed (attempt %d/%d): %s",
                            func.__name__,
                            attempt,
                            attempts,
                            exc,
                        )
                    if attempt < attempts:
                        time.sleep(delay)
                        delay *= 2
            assert last_exc is not None
            raise last_exc

        return wrapper

    return decorator


def notify_discord(message: str, title: str = "Dopamine Detox Club") -> bool:
    """Send an optional Discord webhook message. No-op if URL is not set."""
    webhook = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook:
        return False
    logger = get_logger("notify")
    try:
        resp = requests.post(
            webhook,
            json={"content": f"**{title}**\n{message[:1900]}"},
            timeout=10,
        )
        resp.raise_for_status()
        return True
    except requests.RequestException as exc:
        logger.warning("Discord notification failed (non-fatal): %s", exc)
        return False
