"""Scheduler tests driven by a fake clock and a stub runner."""

from __future__ import annotations

import db as db_module
import scheduler as scheduler_module
from datetime import datetime, timedelta, timezone


class FakeClock:
    def __init__(self, start: datetime):
        self.now = start

    def tick(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    def __call__(self) -> datetime:
        return self.now


def make_run_fn(results: dict[str, object]):
    """results maps name -> object (RunResult-like shim)."""
    def run_fn(spec, prev_value, **kwargs):
        value = results.get(spec["name"])
        if isinstance(value, Exception):
            raise value
        return value
    return run_fn


def result_stub(parsed="10", met=True, raw="raw text", error=None):
    import runner

    out = runner.RunResult(raw_text=raw, parsed_value=parsed, condition_met=met, error=error)
    return out


def make_db(tmp_path):
    return db_module.Database(tmp_path / "test.db")


def add_automation(database, spec, *, expires_hours=1):
    name = spec["name"]
    expires = (datetime.now(timezone.utc) + timedelta(hours=expires_hours)).isoformat(
        timespec="seconds")
    next_run = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    automation_id = database.create_automation(name, spec, expires_at=expires, next_run_at=next_run)
    return automation_id


def base_spec(name, *, op=">=", value="10", on_fire="stop", interval_name="30"):
    return {
        "name": name,
        "fetch": {"url": "https://example.com", "mode": "http"},
        "extract": {"type": "css", "selector": "#v"},
        "parse": "number",
        "condition": {"op": op, "value": value},
        "every": interval_name,
        "interval_seconds": 30,
        "on_fire": on_fire,
    }


class Collector:
    """on_event stub that records payloads and reports delivery."""

    def __init__(self, deliver=True):
        self.payloads = []
        self.deliver = deliver

    def __call__(self, payload: dict) -> bool:
        self.payloads.append(payload)
        return self.deliver


def build(db, clock, run_fn=None, on_event=None):
    import config as config_module

    cfg = config_module.Config({"allowlist": ["*"],
                                "max_events_per_hour_per_automation": 3,
                                "max_raw_text_chars": 2000})
    return scheduler_module.Scheduler(db, cfg, on_event=on_event, run_fn=run_fn, now_fn=clock)


class TestFireStop:
    def test_fires_once_and_stops(self, tmp_path):
        db = make_db(tmp_path)
        clock = FakeClock(datetime.now(timezone.utc))
        automation_id = add_automation(db, base_spec("watcher"))
        collector = Collector()
        run_fn = make_run_fn({"watcher": result_stub(parsed="12", met=True)})

        sched = build(db, clock, run_fn, collector)
        sched.tick()

        auto = db.get_automation(automation_id)
        assert auto["status"] == "fired"
        assert auto["fired_at"] is not None
        events = db.events_for_automation(automation_id)
        assert len(events) == 1
        assert events[0]["type"] == "fired"
        # delivered -> notified
        assert events[0]["notified"] == 1
        # a second tick does nothing (status is no longer 'active')
        clock.tick(60)
        sched.tick()
        assert len(db.events_for_automation(automation_id)) == 1

    def test_when_condition_not_met_stays_active(self, tmp_path):
        db = make_db(tmp_path)
        clock = FakeClock(datetime.now(timezone.utc))
        automation_id = add_automation(db, base_spec("watcher"))
        run_fn = make_run_fn({"watcher": result_stub(parsed="2", met=False)})
        sched = build(db, clock, run_fn, Collector())
        sched.tick()
        auto = db.get_automation(automation_id)
        assert auto["status"] == "active"
        assert auto["last_condition_met"] == 0
        assert db.events_for_automation(automation_id) == []

    def test_error_marks_failed_and_pushes(self, tmp_path):
        """Acceptance: broken automation -> failed + event recorded and pushed."""
        db = make_db(tmp_path)
        clock = FakeClock(datetime.now(timezone.utc))
        automation_id = add_automation(db, base_spec("broken"))
        collector = Collector()
        run_fn = make_run_fn({"broken": RuntimeError("HTTP 503: server is down")})
        sched = build(db, clock, run_fn, collector)
        sched.tick()

        auto = db.get_automation(automation_id)
        assert auto["status"] == "failed"
        assert "503" in auto["last_error"]
        types = [e["type"] for e in db.events_for_automation(automation_id)]
        assert types == ["failed"]
        assert collector.payloads[0]["event_type"] == "failed"
        # failed automations are never due again
        clock.tick(120)
        sched.tick()
        assert db.run_count(automation_id) == 1


class TestRearm:
    def test_rearm_requires_new_edge(self, tmp_path):
        """Rearm cooldown: met continuously -> one event; drop, rise again -> second."""
        db = make_db(tmp_path)
        clock = FakeClock(datetime.now(timezone.utc))
        automation_id = add_automation(db, base_spec("rearm", on_fire="rearm"))
        states = [
            result_stub(met=True, parsed="1"),    # first run, no prior -> fire
            result_stub(met=True, parsed="2"),    # still met -> no event
            result_stub(met=False, parsed="0"),   # drop
            result_stub(met=True, parsed="3"),    # new rising edge -> fire
            result_stub(met=True, parsed="4"),    # still met -> no event
        ]

        def run_fn(spec, prev, **kwargs):
            return states.pop(0)

        collector = Collector()
        sched = build(db, clock, run_fn, collector)
        for _ in range(5):
            clock.tick(30)
            sched.tick()

        fired = [e for e in db.events_for_automation(automation_id) if e["type"] == "fired"]
        assert len(fired) == 2
        auto = db.get_automation(automation_id)
        assert auto["status"] == "active"


class TestChangedOp:
    def test_changed_fires_each_change_with_rearm(self, tmp_path):
        db = make_db(tmp_path)
        clock = FakeClock(datetime.now(timezone.utc))
        automation_id = add_automation(db, base_spec("ch", op="changed",
                                                    value="", on_fire="rearm"))
        parsed_values = iter(["1", "2", "2", "3"])

        def run_fn(spec, prev, **kwargs):
            parsed = next(parsed_values)
            return result_stub(parsed=parsed, met=str(parsed) != str(prev))

        sched = build(db, clock, run_fn, Collector())
        for _ in range(4):
            clock.tick(30)
            sched.tick()
        events = [e for e in db.events_for_automation(automation_id) if e["type"] == "fired"]
        # changes at run 1 (no prior), run 2 (1->2), run 4 (2->3); run 3 (2->2) is no change
        assert len(events) == 3


class TestExpiry:
    def test_expires_and_reports(self, tmp_path):
        db = make_db(tmp_path)
        clock = FakeClock(datetime.now(timezone.utc))
        automation_id = add_automation(db, base_spec("short"))
        collector = Collector()
        sched = build(db, clock, make_run_fn({}), collector)

        # advance past the 1h expiry
        clock.tick(60 * 61)
        sched.tick()
        auto = db.get_automation(automation_id)
        assert auto["status"] == "expired"
        types = [e["type"] for e in db.events_for_automation(automation_id)]
        assert types == ["expired"]
        assert collector.payloads[0]["event_type"] == "expired"


class TestRateLimit:
    def test_rate_limited_events_not_pushed(self, tmp_path):
        """Cap is 3/hour in build(); the 4th+ are recorded but suppressed."""
        db = make_db(tmp_path)
        clock = FakeClock(datetime.now(timezone.utc))
        automation_id = add_automation(db, base_spec("flapper", on_fire="rearm",
                                                     op="changed"))
        counter = {"n": 0}

        def run_fn(spec, prev, **kwargs):
            counter["n"] += 1
            parsed = f"v{counter['n']}"
            return result_stub(parsed=parsed, met=str(parsed) != str(prev))

        collected = Collector()
        sched = build(db, clock, run_fn, collected)
        for _ in range(10):
            clock.tick(30)
            sched.tick()

        events = db.events_for_automation(automation_id, limit=50)
        assert len(events) >= 10
        # collector saw at most the cap; everything beyond was suppressed
        assert len(collected.payloads) == 3
        suppressed = [e for e in events if "rate limit" in e["payload_json"]]
        assert len(suppressed) >= 7


class TestRestart:
    def test_unnotified_events_survive_and_repush(self, tmp_path):
        """Acceptance: session closed when fired -> event stored unnotified,
        delivered by a fresh scheduler (as after restart)."""
        db = make_db(tmp_path)
        clock = FakeClock(datetime.now(timezone.utc))
        automation_id = add_automation(db, base_spec("later"))
        run_fn = make_run_fn({"later": result_stub(parsed="11", met=True)})

        # first session: no delivery available (on_event always False)
        sched = build(db, clock, run_fn, lambda payload: False)
        sched.tick()
        events = db.events_for_automation(automation_id)
        assert len(events) == 1 and events[0]["notified"] == 0

        # restart: new Database + new Scheduler on the same file delivers.
        db2 = db_module.Database(tmp_path / "test.db")
        assert db2.get_automation(automation_id)["status"] == "fired"  # state survives
        collector = Collector()
        sched2 = build(db2, clock, run_fn, collector)
        sched2.tick()  # retry of the queued event happens here
        assert collector.payloads, "queued event must be re-attempted after restart"
        assert db2.get_automation(automation_id)["status"] == "fired"

    def test_run_retention(self, tmp_path):
        db = make_db(tmp_path)
        clock = FakeClock(datetime.now(timezone.utc))
        automation_id = add_automation(db, base_spec("watcher"))
        run_fn = make_run_fn({"watcher": result_stub(parsed="0", met=False)})
        sched = build(db, clock, run_fn, Collector())
        for _ in range(30):
            clock.tick(30)
            sched.tick()
        assert db.run_count(automation_id) == 20  # cfg run_retention default in build() uses 20
