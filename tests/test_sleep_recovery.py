from copy import deepcopy
from datetime import timedelta

from test_engine import at

pytest_plugins = ["test_engine"]


def test_main_sleep_ends_before_awake_guard_even_after_missed_wake_tick(engine):
    engine.store.data["awake_since"] = at("2026-11-26T07:00").isoformat()
    engine.transition(at("2026-11-27T01:00"))
    assert not engine.state(at("2026-11-27T08:00"))["sleeping"]
    state, _ = engine.transition(at("2026-11-27T08:00"))
    assert state["awake_since"] == at("2026-11-27T07:00").isoformat()
    assert sum(row["kind"] == "wake" for row in engine.store.data["events"]) == 1
    engine.transition(at("2026-11-27T08:01"))
    assert sum(row["kind"] == "wake" for row in engine.store.data["events"]) == 1


def test_legacy_sleeping_daytime_recovers_without_mutating_read_queries(engine):
    engine.store.data["awake_since"] = at("2026-11-26T07:00").isoformat()
    engine.store.data["last_state"] = {"sleeping": True, "block_id": "old-lunch"}
    before = deepcopy(engine.store.data)
    state = engine.state(at("2026-11-27T12:30"))
    assert not state["sleeping"]
    assert engine.store.data == before
    engine.transition(at("2026-11-27T12:30"))
    assert engine.store.data["awake_since"] == at("2026-11-27T07:00").isoformat()


def test_forced_rest_starts_when_observed_not_at_old_awake_deadline(engine):
    engine.config.preset = "custom"
    from test_mai_day.config_models import Block

    week = engine.config.preset_map["custom"]
    week.weekdays = week.weekend = [Block(start="00:00", end="23:59", title="通宵")]
    engine.store.data["awake_since"] = at("2026-11-25T00:00").isoformat()
    start = at("2026-11-26T20:00")
    assert engine.transition(start)[0]["sleeping"]
    assert engine.state(start + timedelta(hours=7))["sleeping"]
    assert not engine.transition(start + timedelta(hours=8))[0]["sleeping"]


def test_temporary_wake_does_not_reset_forced_rest(engine):
    engine.store.data["forced_rest"] = {
        "start": at("2026-11-26T20:00").isoformat(),
        "end": at("2026-11-27T04:00").isoformat(),
    }
    engine.store.data["wake_until"] = at("2026-11-26T20:15").isoformat()
    assert not engine.transition(at("2026-11-26T20:01"))[0]["sleeping"]
    assert engine.state(at("2026-11-26T20:16"))["sleeping"]
