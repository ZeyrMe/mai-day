import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_mai_day.engine import Engine, initial_state
from test_mai_day.runtime import StateFile


@pytest.mark.asyncio
async def test_panel_snapshot_and_actions(plugin_class, tmp_path):
    plugin = plugin_class()
    plugin.set_plugin_config({"plugin": {"config_version": "0.1.0"}, "preset": "worker"})
    plugin.store = StateFile(tmp_path / "life.json", initial_state())
    plugin.engine = Engine(plugin.config, plugin.store)

    async def fake_get(*args, **kwargs):
        return False

    async def fake_adjust(*args, **kwargs):
        return {"success": False}

    plugin._set_context(
        SimpleNamespace(
            api=SimpleNamespace(get=fake_get),
            frequency=SimpleNamespace(get_adjust=fake_adjust),
        )
    )

    snap = await plugin.api_panel_snapshot()
    assert snap["success"] is True
    data = snap["data"]
    assert data["ready"] is True
    assert data["enabled"] is True
    assert data["preset"] == "worker"
    assert len(data["effective_blocks"]) > 0
    assert "weekdays" in data["week_template"]

    added = await plugin.api_panel_action(
        "add_manual",
        {"start": "23:40", "end": "23:55", "title": "夜宵测试", "flexibility": "soft"},
    )
    if added["success"]:
        assert added["data"]["block"]["title"] == "夜宵测试"

    note = await plugin.api_panel_action("add_note", {"text": "刚泡了一杯茶"})
    assert note["success"] is True
    assert note["data"]["event"]["kind"] == "self_note"

    bad = await plugin.api_panel_action("unknown_op", {})
    assert bad["success"] is False


@pytest.mark.asyncio
async def test_panel_runtime_schedule_scope_and_async_story(plugin_class, tmp_path):
    plugin = plugin_class()
    plugin.set_plugin_config({"plugin": {"config_version": "0.2.0"}, "enabled": False, "preset": "worker"})
    plugin.store = StateFile(tmp_path / "life.json", initial_state())
    plugin.engine = Engine(plugin.config, plugin.store)
    plugin.engine.now = lambda: datetime.fromisoformat("2026-12-01T18:00:00+08:00")
    plugin._set_context(
        SimpleNamespace(
            api=SimpleNamespace(get=AsyncMock(return_value=None)),
            config=SimpleNamespace(get=AsyncMock(return_value={"value": "松弛人设"})),
            llm=SimpleNamespace(generate=AsyncMock(return_value={"response": '{"summary":"晚间在休息。"}'})),
            frequency=SimpleNamespace(get_adjust=AsyncMock(return_value={"success": False})),
            logger=SimpleNamespace(warning=lambda *a: None),
        )
    )

    saved = await plugin.api_panel_action(
        "save_schedule",
        {
            "preset": "relaxed",
            "daily_polish_enabled": True,
            "story_backfill_enabled": True,
            "week_template": {
                "weekdays": [
                    {
                        "start": "10:00",
                        "end": "23:00",
                        "title": "宅家摸鱼",
                        "flexibility": "open",
                        "sleeping": False,
                        "max_shift_minutes": 7,
                        "negotiable": False,
                        "reply_weight": 0.25,
                    },
                    {
                        "start": "23:00",
                        "end": "10:00",
                        "title": "睡觉",
                        "flexibility": "soft",
                        "sleeping": True,
                    },
                ],
                "weekend": [
                    {
                        "start": "10:00",
                        "end": "23:00",
                        "title": "周末躺平",
                        "flexibility": "open",
                        "sleeping": False,
                    },
                    {
                        "start": "23:00",
                        "end": "10:00",
                        "title": "睡觉",
                        "flexibility": "soft",
                        "sleeping": True,
                    },
                ],
            },
        },
    )
    assert saved["success"] is True
    assert plugin.engine.active_preset() == "relaxed"
    assert plugin.engine.active_week().weekdays[0].title == "宅家摸鱼"
    block = (await plugin.api_panel_snapshot())["data"]["week_template"]["weekdays"][0]
    assert block["max_shift_minutes"] == 7
    assert block["negotiable"] is False
    assert block["reply_weight"] == 0.25
    assert plugin.daily_polish_enabled() is True
    assert plugin.story_backfill_enabled() is True

    scoped = await plugin.api_panel_action(
        "set_group_scope",
        {"platform": "qq", "group_id": "123456", "rule": "exclude", "observation": True},
    )
    assert scoped["success"] is True
    assert plugin.observation("qq", "123456") is True
    assert await plugin.target_in_scope("qq", group_id="123456") is False

    plugin.config.enabled = True
    ended_at = plugin.engine.now() - timedelta(hours=1)
    plugin.engine.event(
        "block_end",
        "宅家摸鱼",
        plugin.engine.now(),
        block={
            "id": "2026-12-01:story1",
            "start": (ended_at - timedelta(hours=1)).isoformat(),
            "end": ended_at.isoformat(),
            "title": "宅家摸鱼",
            "flexibility": "open",
            "sleeping": False,
        },
    )
    triggered = await plugin.api_panel_action("generate_story", {"block_id": "2026-12-01:story1"})
    assert triggered["success"] is True
    assert triggered["data"]["running"] is True
    await asyncio.gather(*list(plugin.story_jobs.values()))
    assert plugin.store.data["block_stories"]["2026-12-01:story1"]["summary"] == "晚间在休息。"
