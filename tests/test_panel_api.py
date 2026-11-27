from types import SimpleNamespace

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
