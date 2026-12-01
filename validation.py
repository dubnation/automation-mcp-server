"""Spec schema validation and safeguard enforcement.

All limits come from Config. Raises ValidationError (a list of human-readable
errors) so MCP tools can return them verbatim.
"""

from __future__ import annotations

import ipaddress
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import config as config_module

FETCH_MODES = ("http", "browser")
EXTRACT_TYPES = ("css", "jsonpath", "regex")
PARSE_TYPES = ("text", "number", "time_hhmm")
OPS = ("<", "<=", ">", ">=", "==", "!=", "contains", "changed")
ON_FIRE = ("stop", "rearm")

_INTERVAL_RE = re.compile(r"^(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?$")


class ValidationError(Exception):
    """Spec rejected; ``errors`` is the list of reasons."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


def parse_interval(spec: dict, cfg: config_module.Config) -> int:
    raw = str(spec.get("every", "1m")).strip()
    match = _INTERVAL_RE.match(raw)
    if not match or raw == "":
        raise_validation(f"invalid interval {raw!r}; examples: '30s', '5m', '1h', '1h30m'")
    hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())
    total = hours * 3600 + minutes * 60 + seconds
    if total == 0:
        raise_validation(f"interval {raw!r} must be greater than zero")
    if total < cfg.min_interval_seconds:
        raise_validation(
            f"interval {raw!r} is below the {cfg.min_interval_seconds}s minimum safeguard"
        )
    if total > cfg.max_interval_seconds:
        raise_validation(f"interval {raw!r} is above the {cfg.max_interval_seconds}s maximum")
    return total


def _validate_url(url: object, cfg: config_module.Config, errors: list[str]) -> None:
    if not isinstance(url, str) or not url.strip():
        errors.append("fetch.url must be a non-empty string")
        return
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        errors.append("fetch.url must use http or https")
        return
    hostname = parsed.hostname
    if not hostname:
        errors.append("fetch.url has no hostname")
        return
    if (parsed.username or parsed.password) or "@" in url.strip().split("//", 1)[1].split("/")[0]:
        errors.append("fetch.url must not contain userinfo")
        return
    if not cfg.domain_allowed(hostname):
        errors.append(
            f"domain {hostname!r} is not in the allowlist; add it to the config file "
            f"({cfg.config_path or 'config.json'}) and retry"
        )
        return
    if not cfg.allow_private_addresses:
        try:
            addr = ipaddress.ip_address(hostname)
        except ValueError:
            addr = None
        if addr is not None and _looks_private(addr):
            errors.append(f"private/loopback IP host {hostname!r} is blocked by the SSRF safeguard")
        elif addr is None and _resolves_private(hostname):
            errors.append(
                f"host {hostname!r} resolves to a private/loopback address; blocked by the SSRF "
                "safeguard (set allow_private_addresses=true in the config only for local testing)"
            )


def _looks_private(addr) -> bool:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _resolves_private(hostname: str) -> bool:
    import socket

    from runner import _ip_is_private  # reuse the same rules

    try:
        infos = socket.getaddrinfo(hostname, None)
    except OSError:
        return False  # let the runner report resolution errors at run time
    return any(_ip_is_private(info[4][0]) for info in infos)


def validate_spec(spec: object, cfg: config_module.Config, existing_active: int = 0) -> dict:
    """Validate an automation spec. Returns the normalized spec dict.

    Raises ValidationError with every reason the spec was rejected.
    """
    errors: list[str] = []
    if not isinstance(spec, dict):
        raise ValidationError(["spec must be a JSON object"])

    name = spec.get("name")
    if not isinstance(name, str) or not name.strip():
        errors.append("spec.name must be a non-empty string")

    fetch = spec.get("fetch")
    if not isinstance(fetch, dict):
        fetch = {}
        errors.append("spec.fetch must be an object")
    else:
        _validate_url(fetch.get("url"), cfg, errors)
        mode = fetch.get("mode", "http")
        if mode not in FETCH_MODES:
            errors.append(f"fetch.mode must be one of {list(FETCH_MODES)}")
        wait_for = fetch.get("wait_for")
        if wait_for is not None and not isinstance(wait_for, str):
            errors.append("fetch.wait_for must be a string")

    extract = spec.get("extract")
    if not isinstance(extract, dict):
        extract = {}
        errors.append("spec.extract must be an object")
    else:
        if extract.get("type") not in EXTRACT_TYPES:
            errors.append(f"extract.type must be one of {list(EXTRACT_TYPES)}")
        selector = extract.get("selector")
        if not isinstance(selector, str) or not selector.strip():
            errors.append("extract.selector must be a non-empty string")

    parse = spec.get("parse", "text")
    if parse not in PARSE_TYPES:
        errors.append(f"parse must be one of {list(PARSE_TYPES)}")

    condition = spec.get("condition")
    if not isinstance(condition, dict):
        condition = {}
        errors.append("spec.condition must be an object")
    else:
        if condition.get("op") not in OPS:
            errors.append(f"condition.op must be one of {list(OPS)}")
        if "value" not in condition:
            errors.append("condition.value is required")

    if parse == "time_hhmm":
        if isinstance(condition, dict) and "value" in condition:
            if not re.match(r"^\s*\d{1,2}:\d{2}\s*$", str(condition["value"])):
                errors.append(
                    f"condition.value {condition['value']!r} must be HH:MM "
                    "when parse is time_hhmm")

    # parse/extract compatibility
    if parse == "time_hhmm" and extract.get("type") not in (None, "css", "regex"):
        errors.append("parse time_hhmm works with css and regex extraction, not jsonpath")

    if errors:
        raise ValidationError(errors)

    # Interval + cap + expiry (these can use errors even after the early exit,
    # but the checks above passed, so run them directly).
    interval_seconds = parse_interval({"every": spec.get("every", "1m")}, cfg)
    expires = _normalize_expires(spec.get("expires"), cfg)

    normalized: dict = {
        "name": (name or "").strip(),
        "fetch": {
            "url": (fetch.get("url") or "").strip(),
            "mode": fetch.get("mode", "http"),
        },
        "extract": {"type": extract.get("type"), "selector": (extract.get("selector") or "").strip()},
        "parse": parse,
        "condition": {"op": condition.get("op"), "value": str(condition.get("value"))},
        "every": spec.get("every", "1m"),
        "interval_seconds": interval_seconds,
        "on_fire": "stop",
    }
    on_fire = spec.get("on_fire", "stop")
    if on_fire not in ON_FIRE:
        raise ValidationError([f"on_fire must be one of {list(ON_FIRE)}"])
    normalized["on_fire"] = on_fire
    if fetch.get("mode") == "browser":
        wait_for = fetch.get("wait_for")
        if wait_for:
            normalized["fetch"]["wait_for"] = wait_for
    if extract.get("type") == "jsonpath" and fetch.get("mode") == "browser":
        raise ValidationError(["browser mode supports only css extraction"])
    note = spec.get("note_for_agent")
    if note is not None:
        if not isinstance(note, str):
            raise ValidationError(["note_for_agent must be a string"])
        if len(note) > 1000:
            raise ValidationError(["note_for_agent must be at most 1000 characters"])
        normalized["note_for_agent"] = note.strip()
    if expires is not None:
        normalized["expires"] = expires.isoformat().replace("+00:00", "Z")
    return normalized


def _normalize_expires(raw: object, cfg: config_module.Config) -> datetime:
    now = datetime.now(timezone.utc)
    if raw is None or raw == "":
        return now + timedelta(hours=cfg.default_expiry_hours)
    if not isinstance(raw, str):
        raise ValidationError(["expires must be an ISO-8601 timestamp"])
    text = raw.strip().replace("Z", "+00:00")
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        raise ValidationError([f"expires {raw!r} is not a valid ISO-8601 timestamp"]) from None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    when = when.astimezone(timezone.utc)
    if when <= now:
        raise ValidationError(["expires must be in the future"])
    if when > now + timedelta(days=cfg.max_expiry_days):
        raise ValidationError([f"expires may be at most {cfg.max_expiry_days} days in the future"])
    return when


def raise_validation(message: str):
    raise ValidationError([message])
