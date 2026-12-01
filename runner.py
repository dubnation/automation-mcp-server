"""Runner: fetch, extract, parse, evaluate condition.

A pure function: spec in, result out. No MCP, no scheduler, no database.
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import threading
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx

__all__ = ["RunResult", "run_once", "close_browser", "evaluate_condition", "parse_value"]

SUPPORTED_OPS = ("<", "<=", ">", ">=", "==", "!=", "contains", "changed")
MAX_REDIRECTS = 5


@dataclass
class RunResult:
    raw_text: str = ""
    """Extracted text. Untrusted data."""
    parsed_value: object = None
    """Value after parsing (str, float, or int minutes for time_hhmm)."""
    prev_value: object = None
    """The previous successful run's parsed value (used by 'changed')."""
    condition_met: bool = False
    error: str | None = None
    meta: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_NUM_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?")
_TIME_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$")


def parse_value(raw: str, kind: str) -> object:
    """Convert raw extracted text to a typed value. Raises ValueError on failure."""
    raw = (raw or "").strip()
    if kind == "text":
        return raw
    if kind == "number":
        match = _NUM_RE.search(raw)
        if not match:
            raise ValueError(f"cannot parse {raw!r} as a number")
        return float(match.group(0).replace(",", ""))
    if kind == "time_hhmm":
        match = _TIME_RE.match(raw)
        if not match:
            raise ValueError(f"cannot parse {raw!r} as HH:MM")
        hours, minutes = int(match.group(1)), int(match.group(2))
        if hours > 23 or minutes > 59:
            raise ValueError(f"{raw!r} is not a valid time of day")
        return hours * 60 + minutes
    raise ValueError(f"unknown parse type: {kind!r}")


def evaluate_condition(parsed: object, prev: object, op: str, condition_value: str) -> bool:
    """Evaluate the condition. All inputs come from the saved spec, not from page data."""
    if op == "changed":
        if prev is None:
            # First run: establish a baseline. Only later differences fire.
            return False
        return str(parsed) != str(prev)
    if op not in SUPPORTED_OPS:
        raise ValueError(f"unknown operator: {op!r}")

    if isinstance(parsed, (int, float)) and not isinstance(parsed, bool):
        left: object = float(parsed)
        try:
            right = float(str(condition_value).replace(",", ""))
        except ValueError:
            raise ValueError(f"condition value {condition_value!r} is not numeric, but the parsed value is")
    elif op in ("==", "!=", "contains"):
        left = str(parsed)
        right = str(condition_value)
    else:
        # Relational ops on text: numeric if both sides parse, else lexicographic.
        try:
            left = float(str(parsed))
            right = float(str(condition_value).replace(",", ""))
        except ValueError:
            left = str(parsed)
            right = str(condition_value)

    if op == "contains":
        return str(right) in str(left)
    if op == "==":
        return left == right
    if op == "!=":
        return left != right
    if op == "<":
        return left < right  # type: ignore[operator]
    if op == "<=":
        return left <= right  # type: ignore[operator]
    if op == ">":
        return left > right  # type: ignore[operator]
    if op == ">=":
        return left >= right  # type: ignore[operator]
    raise ValueError(f"unknown operator: {op!r}")


# ---------------------------------------------------------------------------
# SSRF protection
# ---------------------------------------------------------------------------

def _ip_is_private(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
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


def validate_url_for_fetch(url: str, *, allow_private: bool) -> str:
    """Check scheme and host; returns the hostname. Raises ValueError."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("only http/https URLs are allowed")
    if not parsed.hostname:
        raise ValueError("URL has no hostname")
    if parsed.username or parsed.password:
        raise ValueError("userinfo in URLs is not allowed")
    if not allow_private:
        try:
            infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
        except socket.gaierror as exc:
            raise ValueError(f"cannot resolve host {parsed.hostname!r}: {exc}")
        for info in infos:
            ip = info[4][0]
            if _ip_is_private(ip):
                raise ValueError(
                    f"host {parsed.hostname!r} resolves to a private/loopback address ({ip}); blocked"
                )
    return parsed.hostname


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

def _extract_html(raw_html: str, selector: str) -> str:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(raw_html, "html.parser")
    nodes = soup.select(selector)
    if not nodes:
        raise ValueError(f"selector {selector!r} did not match anything on the page")
    return nodes[0].get_text(" ", strip=True)


def _extract_json(raw_text: str, selector: str) -> str:
    """Minimal JSONPath subset: $.a.b[0].c (leading $ optional)."""
    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        raise ValueError(f"page is not valid JSON/exc: {exc}")
    path = selector.strip()
    if path.startswith("$"):
        path = path[1:]
    if path and path[0] not in ".[":
        path = "." + path  # bare first key: 'current.price' == '$.current.price'
    if not path:
        current = data
    else:
        current = data
        for match in re.finditer(r"\.([A-Za-z0-9_\-]+)|\[(\*|\d+)\]", path):
            key = match.group(1) or match.group(2)
            if isinstance(current, list) and key == "*":
                raise ValueError("jsonpath [*] requires a following key; scalar paths only in v0")
            if isinstance(current, dict):
                if key not in current:
                    raise ValueError(f"jsonpath key {key!r} not found in JSON")
                current = current[key]
            elif isinstance(current, list):
                idx = int(key)
                if idx >= len(current):
                    raise ValueError(f"jsonpath index [{idx}] out of range")
                current = current[idx]
            else:
                raise ValueError(f"jsonpath cannot descend through {type(current).__name__}")
    if isinstance(current, (dict, list)):
        return json.dumps(current)
    return str(current)


def _extract_regex(raw_text: str, selector: str) -> str:
    match = re.search(selector, raw_text, re.DOTALL)
    if not match:
        raise ValueError(f"regex {selector!r} did not match anything")
    if match.groups():
        return match.group(1) or ""
    return match.group(0)


# ---------------------------------------------------------------------------
# Browser mode (Playwright)
# ---------------------------------------------------------------------------

_pw_lock = threading.Lock()
_browser = None
_playwright = None


def _get_browser():
    global _browser, _playwright
    if _browser is not None:
        return _browser
    with _pw_lock:
        if _browser is None:
            from playwright.sync_api import sync_playwright

            _playwright = sync_playwright().start()
            try:
                _browser = _playwright.chromium.launch(headless=True)
            except Exception:
                _playwright.stop()
                _playwright = None
                raise
    return _browser


def close_browser() -> None:
    global _browser, _playwright
    with _pw_lock:
        if _browser is not None:
            try:
                _browser.close()
            except Exception:
                pass
            _browser = None
        if _playwright is not None:
            try:
                _playwright.stop()
            except Exception:
                pass
            _playwright = None


# ---------------------------------------------------------------------------
# The pure runner
# ---------------------------------------------------------------------------

def run_once(
    spec: dict,
    prev_value: object = None,
    *,
    timeout_seconds: float = 15,
    allow_private: bool = False,
    max_raw_text_chars: int = 2000,
    domain_allowed=None,
) -> RunResult:
    """Fetch per spec, extract, parse, evaluate the condition. Never raises.

    domain_allowed(hostname) -> bool is the creation-time allowlist gate; it
    is re-applied to every redirect and subresource hop.
    """
    result = RunResult(prev_value=prev_value)
    try:
        raw, notes = _fetch_and_extract(
            spec,
            timeout_seconds=timeout_seconds,
            allow_private=allow_private,
            domain_allowed=domain_allowed,
        )
        result.raw_text = raw[:max_raw_text_chars]
        result.meta.update(notes)

        parse_kind = spec.get("parse", "text")
        result.parsed_value = parse_value(raw, parse_kind)

        condition = spec["condition"]
        op = condition["op"]
        condition_value = str(condition["value"])
        if parse_kind == "time_hhmm" and op != "contains":
            # Compare times in minutes: the condition value is parsed as HH:MM too.
            condition_value = str(parse_value(condition_value, "time_hhmm"))
        result.condition_met = evaluate_condition(result.parsed_value, prev_value, op, condition_value)
    except ValueError as exc:
        result.error = str(exc)
    except Exception as exc:  # httpx timeouts, playwright errors, etc.
        result.error = f"{type(exc).__name__}: {exc}"
    return result


def _check_hop(
    url: str,
    *,
    allow_private: bool,
    domain_allowed=None,
    hop_label: str = "request URL",
) -> str:
    """Gate one request/redirect hop: scheme, hostname, SSRF, allowlist.

    Returns the hostname. Raises ValueError with a clear reason otherwise.
    """
    try:
        hostname = validate_url_for_fetch(url, allow_private=allow_private)
    except ValueError as exc:
        raise ValueError(f"{hop_label} failed the gate: {exc}") from None
    if domain_allowed is not None and not domain_allowed(hostname):
        raise ValueError(f"{hop_label} points at non-allowlisted host {hostname!r}")
    return hostname


def _fetch_and_extract(spec: dict, *, timeout_seconds: float, allow_private: bool,
                       domain_allowed=None) -> tuple[str, dict]:
    fetch = spec["fetch"]
    url = fetch["url"]
    mode = fetch.get("mode", "http")
    _check_hop(url, allow_private=allow_private, domain_allowed=domain_allowed)

    extract = spec["extract"]
    extract_type = extract["type"]
    selector = extract["selector"]

    notes: dict = {}

    if mode == "http":
        # Follow redirects by hand so every hop passes the same scheme/SSRF/
        # allowlist gate as the initial URL. httpx's follow_redirects would
        # bypass those checks.
        with httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=False,
            headers={"User-Agent": "automation-mcp/0.1 (+localhost automation runner)"},
        ) as client:
            response = None
            current = url
            for hop in range(MAX_REDIRECTS + 1):
                response = client.get(current)
                if response.is_redirect:
                    if hop == MAX_REDIRECTS:
                        raise ValueError(f"too many redirects (limit {MAX_REDIRECTS})")
                    location = response.headers.get("location")
                    if not location:
                        raise ValueError("redirect without a Location header")
                    current = str(httpx.URL(response.request.url).join(location))
                    _check_hop(
                        current,
                        allow_private=allow_private,
                        domain_allowed=domain_allowed,
                        hop_label=f"redirect (hop {hop + 1})",
                    )
                    continue
                break
            if response.status_code >= 400:
                raise ValueError(f"HTTP {response.status_code} from the page")
            body = response.text
        notes["mode"] = "http"
        notes["final_url"] = str(response.request.url)
        if extract_type == "css":
            return _extract_html(body, selector), notes
        if extract_type == "jsonpath":
            return _extract_json(body, selector), notes
        if extract_type == "regex":
            return _extract_regex(body, selector), notes
        raise ValueError(f"unknown extract type: {extract_type!r}")

    if mode == "browser":
        if extract_type != "css":
            raise ValueError("browser mode supports only css extraction in v0")
        browser = _get_browser()
        page = browser.new_page()

        def gate(route):
            """Block any request (redirect or subresource) to a gated target."""
            try:
                _check_hop(
                    route.request.url,
                    allow_private=allow_private,
                    domain_allowed=domain_allowed,
                    hop_label="page subrequest",
                )
            except ValueError:
                route.abort()
                return
            route.continue_()

        try:
            page.route("**/*", gate)
            page.set_default_timeout(timeout_seconds * 1000)
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_seconds * 1000)
            wait_for = fetch.get("wait_for") or selector
            page.wait_for_selector(wait_for, timeout=timeout_seconds * 1000)
            text = page.locator(selector).first.inner_text(timeout=timeout_seconds * 1000)
        finally:
            page.close()
        notes["mode"] = "browser"
        if not (text or "").strip():
            raise ValueError(f"selector {selector!r} matched but its text is empty")
        return text.strip(), notes

    raise ValueError(f"unknown fetch mode: {mode!r}")
