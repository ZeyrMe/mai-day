from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from conftest import module
from test_engine import at
from test_mai_day.config_models import Block
from test_mai_day.engine import Engine, initial_state, parse
from test_mai_day.runtime import StateFile

pytest_plugins = ["test_engine"]


@pytest.fixture
def night(engine):
    engine.config.preset = "custom"
    engine.config.volatility_level = "natural"
    settings = engine.config.volatility["natural"]
    settings.jitter_minutes = 0
    settings.micro_probability = 0
    blocks = [
        Block(start="08:00", end="01:00", title="自由"),
        Block(start="01:00", end="08:00", title="睡觉", sleeping=True),
    ]
    week = engine.config.preset_map["custom"]
    week.weekdays, week.weekend = blocks, blocks
    for offset in range(-1, 3):
        engine.plan(at("2026-12-05T00:00").date() + timedelta(days=offset))
    return engine


def sleep_block(engine, day="2026-12-05"):
    return next(row for row in engine.store.data["plans"][day]["blocks"] if row["sleeping"])


def test_busy_chat_cannot_compound_compensation_or_sleep_through_the_day(night):
    original = deepcopy(sleep_block(night))
    for minute in range(136):
        now = at("2026-12-05T00:45") + timedelta(minutes=minute)
        night.defer_sleep(now)
        overlay = night.store.data["overlays"].get(original["id"], {})
        if "end" in overlay:
            assert parse(overlay["end"]) <= at("2026-12-05T08:30")
    overlay = night.store.data["overlays"][original["id"]]
    assert parse(overlay["start"]) == at("2026-12-05T03:00")
    assert overlay["compensation_minutes"] == 30
    assert sleep_block(night) == original
    assert night.state(at("2026-12-05T03:01"))["sleeping"]
    assert not night.state(at("2026-12-05T09:00"))["sleeping"]
    assert not night.state(at("2026-12-05T18:00"))["sleeping"]
    assert not night.state(at("2026-12-06T00:30"))["sleeping"]
    assert night.state(at("2026-12-06T01:30"))["sleeping"]


def test_messages_in_same_minute_do_not_change_debt_or_emit_events(night):
    original = sleep_block(night)
    assert night.defer_sleep(at("2026-12-05T00:55:01"))
    before = deepcopy(night.store.data)
    for second in range(2, 60):
        assert not night.defer_sleep(at(f"2026-12-05T00:55:{second:02}"))
    assert night.store.data == before
    assert night.defer_sleep(at("2026-12-05T00:56:01"))
    events = [row for row in night.store.data["events"] if row["kind"] == "sleep_deferred"]
    assert len(events) == 2
    assert all(row["original_start"] == original["start"] for row in events)
    assert night.store.data["sleep_debt_minutes"] == 11


def test_hard_bedtime_stays_on_same_night_when_deferral_crosses_midnight(engine):
    engine.config.volatility_level = "natural"
    engine.config.volatility["natural"].jitter_minutes = 0
    original = next(
        row
        for row in engine.effective_blocks(at("2026-11-26T22:55"))
        if row["sleeping"] and parse(row["start"]) > at("2026-11-26T22:55")
    )
    for minute in range(250):
        engine.defer_sleep(at("2026-11-26T22:55") + timedelta(minutes=minute))
    overlay = engine.store.data["overlays"][original["id"]]
    assert parse(overlay["start"]) == at("2026-11-27T03:00")
    assert parse(overlay["end"]) <= parse(original["end"]) + timedelta(minutes=30)
    assert not engine.store.data["plans"]


def test_revised_sleep_uses_revised_source_times_and_locked_compensation_limit(night):
    original = sleep_block(night)
    revised = {
        **original,
        "id": "revision:test:" + original["id"],
        "start": at("2026-12-05T01:30").isoformat(),
        "end": at("2026-12-05T08:45").isoformat(),
    }
    night.store.data.setdefault("future_revisions", {})["2026-12-05"] = {
        "blocks": [revised],
        "suppressed": [original["id"]],
    }
    night.add_manual(
        Block(start="08:50", end="09:30", title="约定", flexibility="locked"),
        at("2026-12-05T00:00"),
    )
    assert night.defer_sleep(at("2026-12-05T01:25"))
    overlay = night.store.data["overlays"][revised["id"]]
    assert parse(overlay["end"]) == at("2026-12-05T08:50")
    assert overlay["compensation_minutes"] == 5
    assert night.store.data["events"][-1]["original_start"] == revised["start"]


def test_locked_appointment_splitting_sleep_does_not_become_compensation_baseline(night):
    original = sleep_block(night)
    night.add_manual(
        Block(start="02:00", end="02:30", title="约定", flexibility="locked"),
        at("2026-12-05T00:00"),
    )
    assert night.defer_sleep(at("2026-12-05T00:55"))
    overlay = night.store.data["overlays"][original["id"]]
    assert parse(overlay["end"]) == at("2026-12-05T08:10")
    for minute in range(55):
        night.defer_sleep(at("2026-12-05T01:00") + timedelta(minutes=minute))
    assert parse(overlay["start"]) == at("2026-12-05T02:00")


def test_corrupt_legacy_overlay_is_repaired_on_restart_and_wakes_once(night):
    original = deepcopy(sleep_block(night))
    broken = {
        "start": at("2026-12-05T01:21:13").isoformat(),
        "end": at("2026-12-06T01:27:41").isoformat(),
        "compensation_minutes": 28.684,
    }
    night.store.data["overlays"][original["id"]] = broken.copy()
    night.store.data["last_state"] = {
        "sleeping": True,
        "block_id": original["id"],
        "block": {**original, **broken},
    }
    night.store.save()
    restarted = Engine(night.config, StateFile(night.store.path, initial_state()))
    now = at("2026-12-05T18:00")
    assert restarted.repair_sleep_overlays(now) == [original["id"]]
    assert not restarted.transition(now)[0]["sleeping"]
    restarted.transition(now + timedelta(seconds=1))
    assert restarted.repair_sleep_overlays(now) == []
    events = restarted.store.data["events"]
    assert len([row for row in events if row["kind"] == "wake"]) == 1
    repairs = [row for row in events if row["kind"] == "sleep_overlay_repaired"]
    assert len(repairs) == 1
    assert repairs[0]["original_overlay"] == broken
    assert sleep_block(restarted) == original
    restarted.store.save()
    again = Engine(night.config, StateFile(night.store.path, initial_state()))
    assert again.repair_sleep_overlays(now) == []
    assert not again.state(now)["sleeping"]


async def test_plugin_startup_repairs_before_catchup_and_persists_the_recovery(night, monkeypatch):
    block = sleep_block(night)
    night.store.data["overlays"][block["id"]] = {
        "start": at("2026-12-05T01:21:13").isoformat(),
        "end": at("2026-12-06T01:27:41").isoformat(),
        "compensation_minutes": 28.684,
    }
    night.store.data["last_state"] = {"sleeping": True, "block_id": block["id"], "block": block}
    night.store.save()
    now = at("2026-12-05T18:00")
    monkeypatch.setattr(Engine, "now", lambda self: now)
    plugin = module.Plugin()
    plugin.set_plugin_config({"plugin": {"config_version": "0.1.0"}, "enabled": True})
    plugin._set_context(
        SimpleNamespace(
            paths=SimpleNamespace(data_dir=night.store.path.parent),
            config=SimpleNamespace(get=AsyncMock(return_value="")),
            logger=Mock(),
        )
    )
    plugin.loop = AsyncMock()
    plugin.coordination.catchup = AsyncMock()
    await plugin.on_load()
    await plugin.task
    assert not plugin.engine.state(now)["sleeping"]
    plugin.ctx.logger.warning.assert_called_once()
    plugin.coordination.catchup.assert_awaited_once()
    sleeping, previous = plugin.coordination.catchup.call_args.args
    assert not sleeping and previous["sleeping"]
    await plugin.flush_state()
    persisted = StateFile(night.store.path, initial_state())
    assert parse(persisted.data["overlays"][block["id"]]["end"]) < at("2026-12-05T08:30")
    assert len([row for row in persisted.data["events"] if row["kind"] == "wake"]) == 1


@pytest.mark.parametrize("compensation", [0, 30])
def test_repair_preserves_valid_overlays_and_settled_debt(night, compensation):
    block = sleep_block(night)
    night.store.data["overlays"][block["id"]] = {
        "start": at("2026-12-05T01:20").isoformat(),
        "end": (parse(block["end"]) + timedelta(minutes=compensation)).isoformat(),
        "compensation_minutes": compensation,
        "compensated": True,
    }
    before = deepcopy(night.store.data)
    assert night.repair_sleep_overlays(at("2026-12-05T18:00")) == []
    assert night.store.data == before


def test_repair_caps_legacy_start_at_source_nights_hard_bedtime(night):
    block = sleep_block(night)
    night.store.data["overlays"][block["id"]] = {
        "start": at("2026-12-06T02:00").isoformat(),
        "end": at("2026-12-06T08:00").isoformat(),
        "compensation_minutes": 0,
    }
    assert night.repair_sleep_overlays(at("2026-12-05T18:00")) == [block["id"]]
    overlay = night.store.data["overlays"][block["id"]]
    assert parse(overlay["start"]) == at("2026-12-05T03:00")
    assert overlay["end"] == block["end"]


def test_private_multiplier_and_debt_disabled_still_obey_source_deadline(night):
    night.config.volatility["natural"].sleep_debt = False
    assert night.defer_sleep(at("2026-12-05T00:55"), multiplier=1.3)
    overlay = night.store.data["overlays"][sleep_block(night)["id"]]
    assert parse(overlay["start"]) == at("2026-12-05T01:14")
    assert "end" not in overlay
    assert night.store.data["sleep_debt_minutes"] == 0
    assert not night.defer_sleep(at("2026-12-05T09:00"), multiplier=1.3)


@pytest.mark.parametrize("legacy", [False, True])
def test_block_end_is_not_repeated_when_overlay_changes_start(night, legacy):
    block = sleep_block(night)
    now = at("2026-12-05T18:00")
    if legacy:
        night.event("block_end", "", now, event_id=f"end:{block['id']}:{block['start']}", block=block)
    else:
        night.transition(at("2026-12-05T02:00"))
        night.transition(now)
    night.store.data["last_state"] = {
        "sleeping": False,
        "block_id": block["id"],
        "start": at("2026-12-05T01:20").isoformat(),
        "block": {**block, "start": at("2026-12-05T01:20").isoformat()},
    }
    night.transition(now)
    assert len([row for row in night.store.data["events"] if row["kind"] == "block_end"]) == 1
