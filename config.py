"""Configuration: allowlist, limits, and default safeguards.

Loaded from a JSON config file. Resolution order for the config path:

1. ``AUTOMATIONS_CONFIG`` environment variable
2. ``config.json`` next to this file

The default shipped ``config.json`` is a permissive development default
(domain allowlist ``["*"]``). ``config.example.json`` shows the locked-down
setup: an empty allowlist (which rejects every domain until domains are
deliberately added) and private-addresses disabled.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent

CONFIG_PATH = Path(os.environ.get("AUTOMATIONS_CONFIG") or PROJECT_DIR / "config.json")
DB_PATH = Path(os.environ.get("AUTOMATIONS_DB") or PROJECT_DIR / "data" / "automations.db")

DEFAULTS = {
    # Domain allowlist. Empty list = reject everything (fail closed).
    # "*" as a single entry allows any public domain.
    "allowlist": ["*"],
    # SSRF protection: reject loopback / private / link-local IP ranges.
    # Turn on only for local development against dummy pages.
    "allow_private_addresses": True,
    "max_active_automations": 20,
    "min_interval_seconds": 30,
    "max_interval_seconds": 86400,
    "default_expiry_hours": 24,
    "max_expiry_days": 7,
    "timeout_seconds": 15,
    "max_events_per_hour_per_automation": 10,
    "max_consecutive_failures": 3,
    "run_retention_per_automation": 20,
    "max_raw_text_chars": 2000,
    "max_event_text_chars": 500,
    "scheduler_poll_seconds": 2.5,
}


class Config:
    """Validated configuration values with safe fallbacks."""

    def __init__(self, data: dict | None = None, *, config_path: Path | None = None):
        merged = dict(DEFAULTS)
        if data:
            merged.update(data)
        self.allowlist: list[str] = [str(d).lower() for d in merged["allowlist"]]
        self.allow_private_addresses: bool = bool(merged["allow_private_addresses"])
        self.max_active_automations: int = int(merged["max_active_automations"])
        self.min_interval_seconds: int = int(merged["min_interval_seconds"])
        self.max_interval_seconds: int = int(merged["max_interval_seconds"])
        self.default_expiry_hours: int = int(merged["default_expiry_hours"])
        self.max_expiry_days: int = int(merged["max_expiry_days"])
        self.timeout_seconds: float = float(merged["timeout_seconds"])
        self.max_events_per_hour_per_automation: int = int(merged["max_events_per_hour_per_automation"])
        self.max_consecutive_failures: int = int(merged["max_consecutive_failures"])
        self.run_retention_per_automation: int = int(merged["run_retention_per_automation"])
        self.max_raw_text_chars: int = int(merged["max_raw_text_chars"])
        self.max_event_text_chars: int = int(merged["max_event_text_chars"])
        self.scheduler_poll_seconds: float = float(merged["scheduler_poll_seconds"])
        self.config_path = config_path

    @property
    def allow_all_domains(self) -> bool:
        return "*" in self.allowlist

    def domain_allowed(self, hostname: str) -> bool:
        """True when hostname matches the allowlist (exact, suffix, or '*')."""
        host = (hostname or "").lower().rstrip(".")
        if not host:
            return False
        if self.allow_all_domains:
            return True
        for entry in self.allowlist:
            entry = entry.lower().lstrip(".")
            if not entry:
                continue
            if host == entry or host.endswith("." + entry):
                return True
        return False

    def serialize(self) -> dict:
        return {
            "allowlist": self.allowlist,
            "allow_private_addresses": self.allow_private_addresses,
        }


def load_config(path: Path | None = None) -> Config:
    """Load a Config from disk; a missing or invalid file falls back to DEFAULTS."""
    path = path or CONFIG_PATH
    data: dict = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            content = fh.read()
        if content.strip():
            data = json.loads(content)
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    return Config(data, config_path=path)
