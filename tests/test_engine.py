from copy import deepcopy
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from conftest import module
from test_mai_day.config_models import Block, Config, Week
from test_mai_day.engine import Engine, initial_state

ZONE = ZoneInfo("Asia/Shanghai")


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=ZONE)


@pytest.fixture
def engine(tmp_path):
    config = Config(enabled=True, volatility_level="fixed")
    store = module.StateFile(tmp_path / "life.json", initial_state())
    engine = Engine(config, store)
    engine.now = lambda: at("2026-11-26T20:00")
    return engine


def test_restart_and_config_changes_do_not_rewrite_plan(engine):
    before = deepcopy(engine.plan(date(2026, 11, 26)))
    engine.config.preset = "night_owl"
    restarted = Engine(engine.config, module.StateFile(engine.store.path, initial_state()))
    assert restarted.plan(date(2026, 11, 26)) == before


def test_natural_midnight_preserves_overnight_sleep(engine):
    assert engine.calendar_date(at("2026-11-27T02:00")) == date(2026, 11, 27)
    assert engine.state(at("2026-11-27T02:00"))["sleeping"]
    assert engine.state(at("2026-11-27T05:30"))["sleeping"]
    assert not engine.state(at("2026-11-27T10:00"))["sleeping"]


def test_locked_appointments_never_jitter(engine):
    engine.config.volatility_level = "chaotic"
    plan = engine.plan(date(2026, 11, 26))
    work = next(b for b in plan["blocks"] if b["title"] == "工作")
    assert work["start"].endswith("09:00:00+08:00")
    assert work["end"].endswith("12:00:00+08:00")
    for row in plan["blocks"]:
        assert datetime.fromisoformat(row["end"]) > datetime.fromisoformat(row["start"])


def test_replanning_again_preserves_started_revised_blocks(engine):
    day = date(2026, 11, 26)
    first = engine.replan_future(day, at("2026-11-26T07:00"))
    active = first[0]
    now = datetime.fromisoformat(active["start"]) + timedelta(minutes=1)
    engine.replan_future(day, now)
    revision = engine.store.data["future_revisions"][day.isoformat()]
    assert active in revision["blocks"]
    assert [row for row in revision["blocks"] if row["source_id"] == active["source_id"]] == [active]


def test_replan_does_not_reintroduce_an_original_block_already_in_progress(engine, monkeypatch):
    day = date(2026, 11, 26)
    plan = engine.plan(day)
    block = next(row for row in plan["blocks"] if row["flexibility"] != "locked")
    now = datetime.fromisoformat(block["start"]) + timedelta(minutes=1)
    revised = {**block, "start": (now + timedelta(minutes=1)).isoformat()}
    monkeypatch.setattr(engine, "draft", lambda *args, **kwargs: {"blocks": [revised], "sampled_changes": []})
    assert not any(row["source_id"] == block["id"] for row in engine.replan_future(day, now))


def test_append_only_events_are_idempotent(engine):
    now = engine.now()
    first = engine.event("test", "原计划", now, event_id="same")
    assert engine.event("test", "替换原计划", now, event_id="same") == first
    assert len(engine.store.data["events"]) == 1


def test_daily_pruning_preserves_monotonic_revision_and_recent_state(engine):
    now = at("2026-11-27T20:00")
    engine.store.data["events"] = [
        {"id": "old", "at": "2026-11-01T12:00:00+08:00"},
        {"id": "recent", "at": now.isoformat()},
    ]
    engine.store.data["manual"] = [
        {"id": "old", "end": "2026-11-01T13:00:00+08:00"},
        {"id": "recent", "end": "2026-11-28T13:00:00+08:00"},
    ]
    engine.store.data["settlements"]["old"] = {"at": "2026-11-01T12:00:00+08:00"}
    engine.store.data["settlements"]["recent"] = {"at": now.isoformat()}
    old = "2026-11-01T12:00:00+08:00"
    engine.store.data["routes"] = {"old": {"human_at": old}, "recent": {"seen_at": now.isoformat()}}
    engine.store.data["catchup_done"] = {"expired": {"at": old}, "recent": {"at": now.isoformat()}}
    engine.store.data["shared_at"] = {"old": old, "recent": now.isoformat()}
    engine.prune_history(now)
    assert [row["id"] for row in engine.store.data["events"]] == ["recent"]
    assert [row["id"] for row in engine.store.data["manual"]] == ["recent"]
    assert "old" not in engine.store.data["settlements"]
    assert "recent" in engine.store.data["settlements"]
    for state_key in ("routes", "catchup_done", "shared_at"):
        assert list(engine.store.data[state_key]) == ["recent"]
    revision = engine.event_revision
    engine.event("test", "new", now)
    assert engine.event_revision == revision + 1


def test_projection_cache_returns_independent_rows_and_refreshes_when_appointments_change(
    engine, monkeypatch
):
    from unittest.mock import Mock

    project = Mock(wraps=engine._project_blocks)
    monkeypatch.setattr(engine, "_project_blocks", project)
    now = engine.now()
    first = engine.effective_blocks(now)
    first[0]["title"] = "外部修改"
    assert engine.effective_blocks(now + timedelta(minutes=2))[0]["title"] != "外部修改"
    assert project.call_count == 1
    engine.sync_calendar([], now)
    engine.effective_blocks(now)
    assert project.call_count == 2


def test_todos_only_self_or_mutual_and_locked_conflicts_are_visible(engine):
    def todo(owner, key):
        return {
            "id": key,
            "ownership": owner,
            "start": at("2026-11-26T09:00").isoformat(),
            "end": at("2026-11-26T10:00").isoformat(),
            "text": owner,
        }

    plan = engine.plan(date(2026, 11, 26), todos=[todo("other", "1"), todo("mutual", "2")])
    assert not any(row["id"] == "todo:1" for row in plan["blocks"])
    assert any(row["id"] == "todo:2" for row in plan["blocks"])
    assert plan["conflicts"]


def test_manual_locked_collision_rejected_without_partial_write(engine):
    with pytest.raises(ValueError, match="冲突"):
        engine.add_manual(
            Block(start="10:00", end="11:00", title="临时约定", flexibility="locked"), at("2026-11-26T08:00")
        )
    assert engine.store.data["manual"] == []
    assert engine.store.data["events"] == []


def test_manual_evening_activity_is_visible(engine):
    row = engine.add_manual(
        Block(start="19:00", end="20:00", title="吃火锅", flexibility="locked"), at("2026-11-26T18:00")
    )
    assert engine.state(at("2026-11-26T19:30"))["current_block"]["id"] == row["id"]


def test_share_reservation_prevents_double_send_and_receipts_are_idempotent(engine):
    first = engine.reserve("stream", engine.now())
    assert first["value"]
    assert not engine.reserve("stream", engine.now())["value"]
    key = first["lease"]["id"]
    assert engine.settle(key, True, "receipt")["sent"]
    assert engine.settle(key, True, "receipt")["sent"]
    assert len(engine.store.data["events"]) == 1
    assert engine.free("stream", engine.now())[1] == "cooldown"


def test_failed_delivery_does_not_consume_share_budget(engine):
    lease = engine.reserve("stream")["lease"]
    engine.settle(lease["id"], False, "")
    assert engine.free("stream")[0]
    assert engine.store.data["events"] == []


def test_observation_group_never_gets_share_permission(engine):
    from test_mai_day.config_models import Target

    engine.config.passive_observation_groups = [Target(group_id="watch")]
    engine.store.data["routes"]["stream"] = {"platform": "qq", "group_id": "watch"}
    assert engine.free("stream")[1] == "observation_only"


def test_deferral_keeps_original_and_obeys_hard_bedtime(engine):
    engine.config.volatility_level = "natural"
    engine.config.volatility["natural"].jitter_minutes = 0
    day = date(2026, 11, 26)
    plan = deepcopy(engine.plan(day))
    assert engine.defer_sleep(at("2026-11-26T22:55"))
    assert engine.plan(day) == plan
    assert not engine.state(at("2026-11-26T23:05"))["sleeping"]
    for minute in range(240):
        engine.defer_sleep(at("2026-11-26T23:05") + timedelta(minutes=minute))
    assert engine.state(at("2026-11-27T03:01"))["sleeping"]
    assert any(event["kind"] == "sleep_deferred" for event in engine.store.data["events"])


def test_continuous_awake_limit_can_recover(engine):
    custom = Week(
        weekdays=[Block(start="05:00", end="04:59", title="自由")],
        weekend=[Block(start="05:00", end="04:59", title="自由")],
    )
    selected = engine.config.preset_map["custom"]
    selected.weekdays, selected.weekend = custom.weekdays, custom.weekend

    engine.config.preset = "custom"
    engine.store.data["awake_since"] = at("2026-11-25T12:00").isoformat()
    assert engine.transition(at("2026-11-26T12:01"))[0]["sleeping"]
    assert not engine.transition(at("2026-11-27T12:00"))[0]["sleeping"]


def test_completed_main_sleep_resets_awake_window_when_wake_tick_was_missed(engine):
    engine.config.preset = "custom"
    engine.config.nap.enabled = False
    engine.config.preset_map["custom"].weekdays = [
        Block(start="07:00", end="23:00", title="自由", flexibility="open"),
        Block(start="23:00", end="07:00", title="睡觉", flexibility="soft", sleeping=True),
    ]
    engine.config.preset_map["custom"].weekend = engine.config.preset_map["custom"].weekdays
    engine.store.data["awake_since"] = at("2026-11-26T07:00").isoformat()
    state = engine.state(at("2026-11-27T08:00"))
    assert not state["sleeping"]
    assert state["awake_since"] == at("2026-11-27T07:00").isoformat()
    engine.transition(at("2026-11-27T08:00"))
    assert engine.store.data["awake_since"] == at("2026-11-27T07:00").isoformat()
    assert not engine.store.data.get("forced_rest")


def test_completed_sleep_clears_overlapping_forced_rest(engine):
    engine.config.preset = "custom"
    engine.config.nap.enabled = False
    engine.config.preset_map["custom"].weekdays = [
        Block(start="07:00", end="23:00", title="自由", flexibility="open"),
        Block(start="23:00", end="07:00", title="睡觉", flexibility="soft", sleeping=True),
    ]
    engine.config.preset_map["custom"].weekend = engine.config.preset_map["custom"].weekdays
    engine.store.data["awake_since"] = at("2026-11-26T07:00").isoformat()
    engine.store.data["forced_rest"] = {
        "start": at("2026-11-27T07:00").isoformat(),
        "end": at("2026-11-27T15:00").isoformat(),
    }
    state = engine.state(at("2026-11-27T08:00"))
    assert not state["sleeping"]
    assert state["forced_rest"] is None


def test_corrupt_state_is_not_silently_erased(tmp_path):
    path = tmp_path / "life.json"
    path.write_text("corrupt")
    with pytest.raises(ValueError):
        module.StateFile(path, initial_state())
    assert path.read_text() == "corrupt"


def test_v1_presets_and_volatility_migrate_before_sdk_defaults():
    from conftest import module

    plugin = module.Plugin()
    plugin.set_plugin_config(
        {
            "plugin": {"config_version": "0.1.0"},
            "preset": "custom",
            "volatility_level": "fixed",
            "presets": {
                "custom": {
                    "weekdays": [{"title": "自定义旧标题"}],
                    "overrides": {"2": [{"title": "星期覆盖"}]},
                }
            },
            "volatility": {"fixed": {"jitter_minutes": 3}},
        }
    )
    stored = plugin.get_plugin_config_data()
    assert isinstance(stored["presets"], list)
    assert "volatility" not in stored
    assert plugin.config.preset_map["custom"].weekdays[0].title == "自定义旧标题"
    assert plugin.config.preset_map["custom"].override_map["2"][0].title == "星期覆盖"
    assert plugin.config.volatility["fixed"].jitter_minutes == 3
    plugin.set_plugin_config(stored)
    assert plugin.config.volatility["fixed"].jitter_minutes == 3


@pytest.mark.parametrize("preset", ["student", "worker", "night_owl", "relaxed"])
def test_jitter_preserves_shared_boundaries_for_many_days(engine, preset):
    engine.config.preset = preset
    engine.config.volatility_level = "chaotic"
    engine.config.nap.enabled = False
    engine.config.micro_events = []
    for offset in range(35):
        day = date(2026, 11, 1) + timedelta(days=offset)
        plan = engine.draft(day)
        rows = plan["blocks"]
        for left, right in zip(rows, rows[1:]):
            assert left["end"] == right["start"]
        for row in rows:
            assert datetime.fromisoformat(row["end"]) - datetime.fromisoformat(row["start"]) >= timedelta(
                minutes=30
            )
        next_plan = engine.draft(day + timedelta(days=1))
        if (day.weekday() < 5) == ((day + timedelta(days=1)).weekday() < 5):
            assert rows[-1]["end"] == next_plan["blocks"][0]["start"]


def test_soft_block_wins_over_later_open_overlap(engine):
    engine.config.preset = "custom"
    engine.config.preset_map["custom"].weekdays = [
        Block(start="12:00", end="14:00", title="吃饭", flexibility="soft"),
        Block(start="13:00", end="18:00", title="空闲", flexibility="open"),
    ]
    assert engine.state(at("2026-11-26T13:30"))["current_block"]["title"] == "吃饭"


def test_micro_events_only_overlay_long_open_slots(engine):
    engine.config.volatility_level = "chaotic"
    engine.config.volatility["chaotic"].micro_probability = 1
    engine.config.nap.enabled = False
    plan = engine.draft(date(2026, 11, 26))
    by_id = {row["id"]: row for row in plan["blocks"]}
    changes = [c for c in plan["sampled_changes"] if "duration_minutes" in c]
    assert changes
    for change in changes:
        row = by_id[change["block_id"]]
        assert row["flexibility"] == "open"
        assert datetime.fromisoformat(row["end"]) - datetime.fromisoformat(row["start"]) >= timedelta(
            minutes=90
        )
        assert change["duration_minutes"] == 20


def test_low_energy_is_independent_of_volatility_and_supports_midnight(engine):
    assert not engine.config.low_energy.enabled
    engine.config.low_energy.enabled = True
    assert engine.state(at("2026-11-26T14:00"))["low_energy"]
    engine.config.low_energy.start, engine.config.low_energy.end = "22:00", "01:00"
    engine.store.data["wake_until"] = at("2026-11-27T02:00").isoformat()
    assert (
        engine.state(at("2026-11-26T23:00"))["hint_key"] == engine.state(at("2026-11-27T00:30"))["hint_key"]
    )
    assert not engine.state(at("2026-11-27T02:00"))["low_energy"]


def test_legacy_low_energy_migrates_before_defaults_and_new_values_win():
    p = module.Plugin()
    p.set_plugin_config(
        {
            "plugin": {"config_version": "0.2.0"},
            "low_energy_start": "14:00",
            "low_energy_end": "16:00",
            "low_energy_hint": "旧提示",
            "weights": {"low_energy": 0.4},
            "low_energy": {"enabled": False, "hint": ""},
        }
    )
    stored = p.get_plugin_config_data()
    assert p.config.low_energy.start == "14:00" and p.config.low_energy.end == "16:00"
    assert not p.config.low_energy.enabled and p.config.low_energy.hint == ""
    assert p.config.low_energy.weight == 0.4
    assert "low_energy_start" not in stored and "low_energy" not in stored["weights"]
    p.set_plugin_config(stored)
    assert p.get_plugin_config_data() == stored


def test_replan_retains_remaining_segments_of_an_activity_already_started(engine):
    day = date(2026, 11, 26)
    source = "2026-11-26:5"
    first = engine.block_row(day, Block(start="19:00", end="20:00", title="看测评"), source + ":segment:0")
    second = engine.block_row(day, Block(start="20:00", end="21:00", title="收拾桌面"), source + ":segment:1")
    first["source_id"] = second["source_id"] = source
    engine.store.data["plans"][day.isoformat()] = {"blocks": [first, second], "sampled_changes": []}
    engine.replan_future(day, at("2026-11-26T19:30"))
    assert second["id"] not in engine.store.data["future_revisions"][day.isoformat()]["suppressed"]
    assert engine.state(at("2026-11-26T20:30"))["current_block"]["title"] == "收拾桌面"


def test_legacy_low_energy_respects_volatility_energy_and_upgrades_v1_hint():
    from pydantic import ValidationError
    from test_mai_day.config_models import DailyPolishConfig

    fixed = module.Plugin()
    fixed.set_plugin_config(
        {
            "plugin": {"config_version": "0.1.0"},
            "volatility_level": "fixed",
            "low_energy_start": "13:00",
            "low_energy_end": "15:00",
            "low_energy_hint": "，有点困",
        }
    )
    assert not fixed.config.low_energy.enabled
    assert fixed.config.low_energy.hint == "，有点犯困"

    natural = module.Plugin()
    natural.set_plugin_config(
        {
            "plugin": {"config_version": "0.1.0"},
            "volatility_level": "natural",
            "low_energy_hint": "，有点困",
        }
    )
    assert natural.config.low_energy.enabled
    assert natural.config.low_energy.hint == "，有点犯困"

    with pytest.raises(ValidationError):
        DailyPolishConfig(min_split_minutes=60, min_segment_minutes=45)
