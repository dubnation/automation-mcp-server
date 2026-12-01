"""Validation and safeguard tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import config as config_module
import validation as v

FUTURE_OK = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()


def validation_cfg(allow_private: bool = True, allowlist=None):
    return config_module.Config(
        {"allowlist": allowlist if allowlist is not None else ["*"],
         "allow_private_addresses": allow_private,
         "min_interval_seconds": 15})


def good_spec(base_url="https://example.com/value", **overrides):
    spec = {
        "name": "Test watch",
        "fetch": {"url": base_url, "mode": "http"},
        "extract": {"type": "css", "selector": "#value"},
        "parse": "number",
        "condition": {"op": ">", "value": "100"},
        "every": "1m",
        "on_fire": "stop",
    }
    spec.update(overrides)
    return spec


class TestValidSpec:
    def test_good_spec_normalizes(self, cfg):
        out = v.validate_spec(good_spec(), cfg)
        assert out["name"] == "Test watch"
        assert out["interval_seconds"] == 60
        assert out["on_fire"] == "stop"
        assert "expires" in out  # mandatory expiry default
        assert out["fetch"]["url"] == "https://example.com/value"

    def test_expires_respected_when_in_range(self, cfg):
        out = v.validate_spec(good_spec(expires=FUTURE_OK), cfg)
        assert "T" in out["expires"]

    def test_interval_compound(self, cfg):
        out = v.validate_spec(good_spec(every="1h30m"), cfg)
        assert out["interval_seconds"] == 5400


class TestSafeguardRejections:
    """Acceptance: every safeguard rejects with a clear error."""

    def test_interval_under_30s(self):
        spec = good_spec(every="10s")
        with pytest.raises(v.ValidationError) as excinfo:
            v.validate_spec(spec, config_module.Config({"allowlist": ["*"]}))
        assert "minimum" in str(excinfo.value)

    def test_interval_zero(self, cfg):
        with pytest.raises(v.ValidationError):
            v.validate_spec(good_spec(every="0s"), cfg)

    def test_invalid_interval(self, cfg):
        with pytest.raises(v.ValidationError):
            v.validate_spec(good_spec(every="tomorrow"), cfg)

    def test_non_allowlisted_domain(self):
        locked = config_module.Config({"allowlist": []})
        with pytest.raises(v.ValidationError) as excinfo:
            v.validate_spec(good_spec(), locked)
        assert "not in the allowlist" in str(excinfo.value)

    def test_suffix_allowlist_matches_subdomain(self):
        locked = validation_cfg(allowlist=["example.com"])
        out = v.validate_spec(
            good_spec(base_url="https://api.example.com/value"), locked)
        assert out["fetch"]["url"].endswith("/value")

    def test_private_ip_blocked(self, http_base_url):
        with pytest.raises(v.ValidationError) as excinfo:
            v.validate_spec(good_spec(base_url=http_base_url + "/x"),
                            validation_cfg(allow_private=False))
        assert "private" in str(excinfo.value)

    def test_private_hostname_resolving_private_blocked(self):
        with pytest.raises(v.ValidationError) as excinfo:
            v.validate_spec(good_spec(base_url="http://localhost/value"),
                            validation_cfg(allow_private=False))
        assert "private" in str(excinfo.value)

    def test_missing_name(self, cfg):
        with pytest.raises(v.ValidationError) as excinfo:
            v.validate_spec(good_spec(name="   "), cfg)
        assert "name" in str(excinfo.value)

    def test_unknown_op(self, cfg):
        with pytest.raises(v.ValidationError):
            v.validate_spec(good_spec(condition={"op": "start", "value": "1"}), cfg)

    def test_unknown_mode(self, cfg):
        with pytest.raises(v.ValidationError):
            v.validate_spec(good_spec(fetch={"url": good_spec()["fetch"]["url"], "mode": "curl"}), cfg)

    def test_unknown_on_fire(self, cfg):
        with pytest.raises(v.ValidationError):
            v.validate_spec(good_spec(on_fire="explode"), cfg)

    def test_unknown_parse(self, cfg):
        with pytest.raises(v.ValidationError):
            v.validate_spec(good_spec(parse="float"), cfg)

    def test_missing_selector(self, cfg):
        with pytest.raises(v.ValidationError):
            v.validate_spec(good_spec(extract={"type": "css", "selector": "  "}), cfg)

    def test_expires_in_past(self, cfg):
        with pytest.raises(v.ValidationError):
            v.validate_spec(good_spec(expires="2020-01-01T00:00:00Z"), cfg)

    def test_expires_over_max(self, cfg):
        too_far = (datetime.now(timezone.utc) + timedelta(days=8)).isoformat()
        with pytest.raises(v.ValidationError) as excinfo:
            v.validate_spec(good_spec(expires=too_far), cfg)
        assert "7 days" in str(excinfo.value)

    def test_userinfo_url(self, cfg):
        with pytest.raises(v.ValidationError):
            v.validate_spec(good_spec(base_url="https://user:pw@example.com/value"), cfg)

    def test_jsonpath_not_allowed_in_browser_mode(self, cfg):
        spec = good_spec()
        spec["fetch"]["mode"] = "browser"
        spec["extract"] = {"type": "jsonpath", "selector": "$.a"}
        with pytest.raises(v.ValidationError):
            v.validate_spec(spec, cfg)

    def test_non_object_spec(self, cfg):
        with pytest.raises(v.ValidationError):
            v.validate_spec("not a dict", cfg)
