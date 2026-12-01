"""Scheduler: a plain loop with no LLM involvement.

Wakes every few seconds (or when tick() is called directly in tests), finds
automations whose next_run_at is due, runs them, records results, updates
statuses, and hands fired/failed/expired events to the channel module.

Rate limiting is applied here so a flapping condition cannot flood the
session; the rearm cooldown is the rising-edge rule (fires only when the
condition transitions from unmet to met).
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone

import db as db_module
import runner
import config as config_module


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def default_now() -> datetime:
    return datetime.now(timezone.utc)


class Scheduler:
    def __init__(
        self,
        database: db_module.Database,
        cfg: "config_module.Config",
        on_event=None,
        run_fn=None,
        now_fn=None,
    ):
        self.db = database
        self.cfg = cfg
        self.on_event = on_event if on_event is not None else _null_on_event
        self.run_fn = run_fn if run_fn is not None else runner.run_once
        self.now_fn = now_fn if now_fn is not None else default_now
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- public API --------------------------------------------------------

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self.run_forever, daemon=True, name="scheduler")
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def run_forever(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                # Failures are visible: log loudly, never crash the process.
                import logging

                logging.getLogger(__name__).exception("scheduler tick failed")
            self._stop.wait(self.cfg.scheduler_poll_seconds)

    def tick(self) -> None:
        """One pass: deliver queued events, expire, run everything due."""
        now = self.now_fn()
        now_iso = _iso(now)

        self._retry_unnotified()
        self._expire_overdue(now_iso)
        self._retry_unnotified()  # expiry itself may have produced new events

        for auto in self.db.due_automations(now_iso):
            self._run_one(auto, now_iso)

    # -- internals -----------------------------------------------------------

    def _retry_unnotified(self) -> None:
        """Re-attempt delivery of any event still marked unnotified.

        Covers the restart rule (surviving unnotified events) and events that
        fired before the session channel was available.
        """
        for event in self.db.unnotified_events():
            try:
                payload = json.loads(event["payload_json"])
            except ValueError:
                self.db.mark_event_notified(event["id"])
                continue
            if payload.get("rate_limited"):
                self.db.mark_event_notified(event["id"])
                continue
            if self.on_event(payload):
                self.db.mark_event_notified(event["id"])

    def _expire_overdue(self, now_iso: str) -> None:
        for auto in self.db.expired_automations(now_iso):
            self.db.update_automation(auto["id"], status="expired", last_error=None)
            self._record_and_push(
                auto, "expired", now_iso,
                summary="Automation expired and stopped running.",
            )

    def _run_one(self, auto: dict, now_iso: str) -> None:
        spec = json.loads(auto["spec_json"])
        # last_value is stored as str(parsed_value); pass it through unchanged
        # so 'changed' compares representations consistently across runs.
        prev_value = auto["last_value"]

        try:
            result = self.run_fn(
                spec,
                prev_value,
                timeout_seconds=self.cfg.timeout_seconds,
                allow_private=self.cfg.allow_private_addresses,
                max_raw_text_chars=self.cfg.max_raw_text_chars,
                domain_allowed=self.cfg.domain_allowed,
            )
        except Exception as exc:  # a fetcher that raises becomes a failed run
            result = runner.RunResult(error=f"{type(exc).__name__}: {exc}")
        self.db.add_run(
            auto["id"], now_iso,
            result.raw_text[: self.cfg.max_raw_text_chars],
            _value_str(result.parsed_value, result.error),
            result.condition_met if not result.error else None,
            result.error,
            max_runs=self.cfg.run_retention_per_automation,
        )

        interval_iso = _iso(
            self.now_fn() + timedelta(seconds=int(spec.get("interval_seconds", 60)))
        )

        if result.error:
            error = result.error[:300]
            consecutive = int(auto.get("consecutive_errors") or 0) + 1
            if consecutive >= self.cfg.max_consecutive_failures:
                # Transient blips were retried; this is the give-up point.
                self.db.update_automation(
                    auto["id"],
                    status="failed",
                    last_error=error,
                    last_run_at=now_iso,
                    consecutive_errors=consecutive,
                )
                self._record_and_push(
                    auto, "failed", now_iso,
                    summary=(
                        f"Automation gave up and stopped after {consecutive} "
                        f"consecutive errors. Last: {error}"
                    ),
                    raw_text=result.raw_text,
                    error=error,
                )
            else:
                # Grace: stay active and try again on the next slot.
                self.db.update_automation(
                    auto["id"],
                    next_run_at=interval_iso,
                    last_error=error,
                    last_run_at=now_iso,
                    consecutive_errors=consecutive,
                )
            return

        on_fire = spec.get("on_fire", "stop")
        op = (spec.get("condition") or {}).get("op", "==")
        rising_edge = not auto["last_condition_met"]

        if result.condition_met:
            if on_fire == "rearm" and op != "changed" and not rising_edge:
                # Cooldown: stays met continuously, so no new edge; rearm waits.
                self.db.update_automation(
                    auto["id"], next_run_at=interval_iso,
                    last_value=_value_str(result.parsed_value),
                    last_run_at=now_iso, last_condition_met=True,
                    consecutive_errors=0,
                )
                return
            self.db.update_automation(
                auto["id"],
                status="fired" if on_fire == "stop" else "active",
                next_run_at=None if on_fire == "stop" else interval_iso,
                last_value=_value_str(result.parsed_value),
                last_run_at=now_iso,
                last_condition_met=True,
                fired_at=now_iso if on_fire == "stop" else auto.get("fired_at"),
                consecutive_errors=0,
            )
            self._record_and_push(
                auto, "fired", now_iso,
                summary=(
                    f"Condition met: {spec.get('parse', 'text')} value "
                    f"{result.parsed_value!r} {op} "
                    f"{(spec.get('condition') or {}).get('value')!r}"
                ),
                parsed_value=result.parsed_value,
                raw_text=result.raw_text,
            )
        else:
            self.db.update_automation(
                auto["id"],
                next_run_at=interval_iso,
                last_value=_value_str(result.parsed_value),
                last_run_at=now_iso,
                last_condition_met=False,
                consecutive_errors=0,
            )

    def _record_and_push(
        self,
        auto: dict,
        event_type: str,
        now_iso: str,
        *,
        summary: str,
        parsed_value: object = None,
        raw_text: str = "",
        error: str | None = None,
    ) -> None:
        """Record the event, apply the per-hour rate limit, then push."""
        spec = json.loads(auto["spec_json"])
        rate_limited = False
        since = _iso(self.now_fn() - timedelta(hours=1))
        if self.db.event_count_since(auto["id"], since) >= self.cfg.max_events_per_hour_per_automation:
            rate_limited = True
            summary += " (suppressed: per-automation event rate limit)"
            error_note = None
        if error and not rate_limited:
            error_note = error
        else:
            error_note = None

        payload = {
            "automation_id": auto["id"],
            "name": auto["name"],
            "event_type": event_type,
            "timestamp": now_iso,
            "summary": summary,
            "parsed_value": _value_str(parsed_value),
            "condition": json.dumps(spec.get("condition", {}), sort_keys=True),
            "note_for_agent": spec.get("note_for_agent", "")[:300],
            "raw_text_excerpt": (raw_text or "")[: self.cfg.max_event_text_chars],
            "error": error_note,
            "rate_limited": rate_limited,
        }
        event_id = self.db.add_event(auto["id"], event_type, payload, now_iso)
        if rate_limited:
            # Deliberately suppressed: mark notified so it is never retried.
            self.db.mark_event_notified(event_id)
        else:
            delivered = self.on_event(payload)
            if delivered:
                self.db.mark_event_notified(event_id)


def _value_str(value, error: str | None = None) -> str:
    if error:
        return ""
    return str(value) if value is not None else ""


def _null_on_event(payload: dict) -> bool:
    return False
