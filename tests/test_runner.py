"""Runner tests against the local dummy pages (static and JS-rendered)."""

from __future__ import annotations

import time

import pytest

import runner


def make_spec(url, *, mode="http", extract="css", selector="#clock-time",
              parse_kind="text", op="==", value="08:45", wait_for=None):
    fetch = {"url": url, "mode": mode}
    if wait_for:
        fetch["wait_for"] = wait_for
    return {
        "name": "test",
        "fetch": fetch,
        "extract": {"type": extract, "selector": selector},
        "parse": parse_kind,
        "condition": {"op": op, "value": value},
    }


def run_http_page(base_url, page, **kwargs):
    return runner.run_once(make_spec(f"{base_url}/{page}", **kwargs), allow_private=True)


class TestRunResults:
    def test_static_page_read_and_condition(self, http_base_url):
        """Acceptance: static page read in http mode, condition evaluates correctly."""
        result = run_http_page(http_base_url, "static_page.html",
                               parse_kind="time_hhmm", op=">=", value="09:00")
        assert result.error is None
        assert result.raw_text == "08:45"
        assert result.parsed_value == 8 * 60 + 45
        assert result.condition_met is False

    def test_static_page_met(self, http_base_url):
        result = run_http_page(http_base_url, "static_page.html",
                               parse_kind="time_hhmm", op=">=", value="08:00")
        assert result.condition_met is True

    def test_js_page_static_mode_sees_raw_html(self, http_base_url):
        """The JS-rendered value is absent in plain http mode (00:00 in source)."""
        result = run_http_page(http_base_url, "js_page.html",
                               selector="#js-clock",
                               parse_kind="time_hhmm", op=">=", value="10:00")
        assert result.error is None
        assert result.parsed_value == 0
        assert result.condition_met is False

    def test_js_page_browser_mode_sees_rendered_value(self, http_base_url):
        """Acceptance: JS-rendered page read in browser mode, condition met."""
        result = run_http_page(http_base_url, "js_page.html",
                               mode="browser", selector="#js-clock",
                               parse_kind="time_hhmm", op=">=", value="10:00")
        runner.close_browser()
        assert result.error is None, result.error
        assert result.raw_text == "11:30"
        assert result.parsed_value == 11 * 60 + 30
        assert result.condition_met is True

    def test_jsonpath_and_number(self, http_base_url):
        base = http_base_url
        result = runner.run_once(
            {
                "name": "price",
                "fetch": {"url": f"{base}/data.json", "mode": "http"},
                "extract": {"type": "jsonpath", "selector": "current.price"},
                "parse": "number",
                "condition": {"op": "<", "value": "100"},
            },
            allow_private=True,
        )
        assert result.error is None
        assert result.raw_text == "87.5"
        assert result.parsed_value == 87.5
        assert result.condition_met is True

    def test_regex_extraction(self, http_base_url):
        base = http_base_url
        result = runner.run_once(
            {
                "name": "btc",
                "fetch": {"url": f"{base}/regex_page.html", "mode": "http"},
                "extract": {"type": "regex", "selector": r"BTC is \$([\d,]+)"},
                "parse": "number",
                "condition": {"op": ">", "value": "60000"},
            },
            allow_private=True,
        )
        assert result.error is None
        assert result.parsed_value == 62001.0
        assert result.condition_met is True

    def test_changed_uses_previous_value(self, http_base_url):
        url = f"{http_base_url}/static_page.html"
        same = runner.run_once(make_spec(url, op="changed", value=""),
                               prev_value="08:45", allow_private=True)
        assert same.condition_met is False
        diff = runner.run_once(make_spec(url, op="changed", value=""),
                               prev_value="10:00", allow_private=True)
        assert diff.condition_met is True

    def test_broken_selector_errors_clearly(self, http_base_url):
        """Acceptance: broken selector produces a clear error."""
        result = run_http_page(http_base_url, "static_page.html",
                               selector="#does-not-exist", op="==", value="x")
        assert result.error is not None
        assert "#does-not-exist" in result.error
        assert "did not match" in result.error

    def test_unresolvable_host_errors(self):
        result = runner.run_once(
            make_spec("http://this-host-does-not-exist.invalid/page",
                      op="contains", value="x"),
            allow_private=True,
        )
        assert result.error is not None


class TestParsingAndConditions:
    def test_number_parsing_with_currency(self):
        assert runner.parse_value("$5,203.42", "number") == 5203.42

    def test_number_parsing_failure(self):
        with pytest.raises(ValueError):
            runner.parse_value("no digits here", "number")

    def test_time_parsing_edge(self):
        assert runner.parse_value("09:59", "time_hhmm") == 599
        with pytest.raises(ValueError):
            runner.parse_value("24:00", "time_hhmm")

    @pytest.mark.parametrize("op,value,expected", [
        ("<", "5", False), ("<=", "5", True), (">", "5", False),
        (">=", "5", True), ("==", "5", True), ("!=", "5", False),
        ("contains", "5", True), ("<", "6", True),
    ])
    def test_ops_on_numbers(self, op, value, expected):
        assert runner.evaluate_condition(5.0, None, op, value) == expected

    def test_text_ops(self):
        assert runner.evaluate_condition("hello", None, "contains", "ell") is True
        assert runner.evaluate_condition("a", "a", "==", "a") is True
        assert runner.evaluate_condition("a", "a", "changed", "") is False

    def test_relational_on_text_falls_back_to_lexicographic(self):
        assert runner.evaluate_condition("abc", None, "<", "abd") is True


class TestChangedBaseline:
    def test_changed_with_no_baseline_is_false(self):
        """Reviewer bug 1: 'changed' must not fire on the first run — it
        records a baseline and fires only on later differences."""
        assert runner.evaluate_condition("08:45", None, "changed", "") is False
        assert runner.evaluate_condition("08:45", "08:45", "changed", "") is False
        assert runner.evaluate_condition("09:00", "08:45", "changed", "") is True

    def test_changed_via_run_once_first_run(self, http_base_url):
        url = f"{http_base_url}/static_page.html"
        result = runner.run_once(make_spec(url, op="changed", value=""), allow_private=True)
        assert result.error is None
        assert result.condition_met is False  # baseline, no fire


class TestRedirectGatingAndSsrf:
    """Reviewer fix: redirects must pass the same gate as the initial URL."""

    def test_follows_redirect_within_gate(self, http_base_url):
        """/redirect-to-self is a 302 to the same host; the runner follows it
        by hand and reads the target page."""
        result = runner.run_once(
            make_spec(f"{http_base_url}/redirect-to-self", selector="#clock-time",
                      op="==", value="08:45"),
            allow_private=True)
        assert result.error is None, result.error
        assert result.raw_text == "08:45"

    def test_redirect_to_private_host_blocked_when_disallowed(self, http_base_url):
        """A redirect to a private target must fail with a redirect-specific
        label from the per-hop gate."""
        with pytest.raises(ValueError) as excinfo:
            runner._check_hop("http://127.0.0.1:9/x", allow_private=False,
                              hop_label="redirect (hop 1)")
        assert "redirect" in str(excinfo.value).lower()
        assert "private" in str(excinfo.value).lower()

    def test_redirect_to_non_allowlisted_host_blocked(self, http_base_url):
        """Per-hop allowlist: the redirect target's host must be allowlisted,
        not just the original URL's host."""
        result = runner.run_once(
            make_spec(f"{http_base_url}/redirect-to-localhost", selector="#x",
                      op="==", value="y"),
            allow_private=True,
            domain_allowed=lambda host: host == "127.0.0.1")
        assert result.error is not None
        assert "redirect" in result.error.lower()
        assert "localhost" in result.error.lower()

    def test_redirect_loop_capped(self, http_base_url):
        """More than MAX_REDIRECTS hops must stop with a clear error."""
        result = runner.run_once(
            make_spec(f"{http_base_url}/redirect-self-forever", selector="#x",
                      op="==", value="y"),
            allow_private=True)
        assert result.error is not None
        assert "too many redirects" in result.error.lower()

    def test_private_ip_rejected_when_disallowed(self, http_base_url):
        spec = make_spec(http_base_url + "/static_page.html")
        with pytest.raises(ValueError):
            runner.validate_url_for_fetch(spec["fetch"]["url"], allow_private=False)

    def test_non_http_scheme_rejected(self):
        with pytest.raises(ValueError):
            runner.validate_url_for_fetch("ftp://example.com/x", allow_private=True)

    def test_userinfo_rejected(self):
        with pytest.raises(ValueError):
            runner.validate_url_for_fetch("http://user:pass@example.com/x", allow_private=True)
