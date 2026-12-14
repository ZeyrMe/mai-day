import asyncio
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from conftest import module
from test_mai_day.engine import Engine, initial_state


@pytest.fixture
def plugin(tmp_path):
    plugin = module.Plugin()
    plugin.set_plugin_config({"plugin": {"config_version": "0.1.0"}, "volatility_level": "fixed"})
    plugin.store = module.StateFile(tmp_path / "life.json", initial_state())
    plugin.engine = Engine(plugin.config, plugin.store)
    plugin._set_context(
        SimpleNamespace(
            send=SimpleNamespace(text=AsyncMock(return_value={"sent": True, "message_id": "sent"}))
        )
    )
    return plugin


async def test_sleep_does_not_abort_incoming_messages(plugin):
    plugin.engine.state = lambda *args: {"sleeping": True}
    assert await plugin.observe_message(message={"message_id": "m"}) == {"action": "continue"}


@pytest.mark.parametrize("fail_first", [False, True])
async def test_external_event_is_durable_on_success_even_after_retry(plugin, monkeypatch, fail_first):
    if fail_first:
        with monkeypatch.context() as patch:
            patch.setattr(plugin.store, "_write", Mock(side_effect=OSError("disk full")))
            with pytest.raises(OSError, match="disk full"):
                await plugin.api_event("已分享", "insights", "receipt-1")
        assert plugin.store.dirty
    answer = await plugin.api_event("已分享", "insights", "receipt-1")
    assert answer["success"] and not plugin.store.dirty
    snapshot = module.StateFile(plugin.store.path, initial_state())
    assert snapshot.data["events"] == [answer["data"]]


async def test_sleep_blocks_all_outgoing_and_filters_reply_tool(plugin):
    plugin.engine.state = lambda *args: {"sleeping": True, "phase": "sleep", "anchor": "休息"}
    result = await plugin.before_send(message={"session_id": "s", "processed_plain_text": "普通回复"})
    assert result["action"] == "abort"
    result = await plugin.planner(
        session_id="s",
        items=[],
        item_schema_version=1,
        tool_definitions=[
            {"function": {"name": name}} for name in ["reply", "send_emoji", "query_today_schedule"]
        ],
    )
    assert [row["function"]["name"] for row in result["modified_kwargs"]["tool_definitions"]] == [
        "query_today_schedule"
    ]


async def test_exact_command_output_grant_does_not_open_other_messages(plugin):
    plugin.engine.state = lambda *args: {"sleeping": True, "phase": "sleep"}
    expiry = plugin.engine.now() + timedelta(seconds=30)
    plugin.send_grants[("s", plugin.text_key("指令完成"))] = {
        "id": "command",
        "expires_at": expiry.isoformat(),
    }
    assert (await plugin.before_send(message={"session_id": "s", "processed_plain_text": "指令完成"}))[
        "action"
    ] == "continue"
    assert (await plugin.before_send(message={"session_id": "s", "processed_plain_text": "其他话"}))[
        "action"
    ] == "abort"
    assert (await plugin.before_send(message={"session_id": "another", "processed_plain_text": "指令完成"}))[
        "action"
    ] == "abort"


async def test_missing_circle_uses_local_admin_without_prompt_exposure(plugin):
    from test_mai_day.config_models import Target

    plugin.config.admins = [Target(user_id="SECRET_ADMIN")]
    assert await plugin.is_admin("qq", "SECRET_ADMIN")
    assert "SECRET_ADMIN" not in str(await plugin.api_state())


async def test_disabled_plugin_does_not_accept_admin_commands(plugin):
    from test_mai_day.config_models import Target

    plugin.config.admins = [Target(user_id="admin")]
    plugin.config.enabled = False
    assert not await plugin.is_admin("qq", "admin")
    state, _ = plugin.engine.transition()
    assert state["phase"] == "disabled"


async def test_default_install_leaves_host_replies_and_schedule_untouched(plugin):
    plugin.set_plugin_config({})
    plugin.engine.config = plugin.config
    assert plugin.config.enabled is False
    assert plugin.engine.state()["phase"] == "disabled"
    assert await plugin.before_send(message={"processed_plain_text": "正常回复"}) == {"action": "continue"}
    assert not (await plugin.query_schedule())["success"]
    assert not (await plugin.api_panel_action("replan_future"))["success"]
    assert not plugin.store.data["plans"]
    assert "作息模板" in (await plugin.api_panel_snapshot())["data"]["setup_hint"]
    states = await plugin.get_config_widget_state()
    assert states["wake_now"].disabled
    assert "作息模板" in states["ecosystem_status"].text
    for enabled in (True, False):
        plugin.set_plugin_config({"plugin": {"config_version": "0.1.0"}, "enabled": enabled})
        assert plugin.config.enabled is enabled


async def test_generated_greeting_is_settled_only_after_actual_send(plugin):
    plugin.ctx.maisaka = SimpleNamespace(
        reply=SimpleNamespace(generate=AsyncMock(return_value={"success": True, "text": "自然问候"}))
    )
    state = plugin.engine.state()
    await plugin.send_greeting("s", "早安", state, "greeting")
    assert plugin.store.data["greetings"]["greeting"] == "sent"
    assert plugin.store.data["shared_at"]["s"]
    assert plugin.send_grants == {}


async def test_failed_greeting_is_not_marked_delivered(plugin):
    plugin.ctx.maisaka = SimpleNamespace(
        reply=SimpleNamespace(generate=AsyncMock(return_value={"success": True, "text": "自然问候"}))
    )
    plugin.ctx.send.text.return_value = {"success": False, "sent": False}
    await plugin.send_greeting("s", "早安", plugin.engine.state(), "greeting")
    assert "greeting" not in plugin.store.data["greetings"]
    assert "s" not in plugin.store.data["shared_at"]
    assert not plugin.store.data["leases"]


async def test_share_authorization_rechecks_sleep_at_actual_send(plugin):
    lease = plugin.engine.reserve("s", purpose="greeting:test")["lease"]
    lease["purpose"] = "share"
    plugin.engine.free = lambda *args, **kwargs: (True, "open")
    assert (await plugin.api_authorize(lease["id"], "见闻"))["data"]["value"]
    plugin.engine.free = lambda *args, **kwargs: (False, "busy")
    response = await plugin.before_send(message={"session_id": "s", "processed_plain_text": "见闻"})
    assert response["action"] == "abort"


@pytest.mark.parametrize("sent", [True, False])
async def test_settling_share_revokes_all_its_texts_and_keeps_other_grants(plugin, sent):
    plugin.engine.free = lambda *args, **kwargs: (True, "open")
    lease = plugin.engine.reserve("stream")["lease"]
    other = plugin.engine.reserve("another")["lease"]
    for text in ("草稿", "定稿"):
        assert (await plugin.api_authorize(lease["id"], text))["data"]["value"]
    assert (await plugin.api_authorize(other["id"], "定稿"))["data"]["value"]
    assert not (await plugin.api_settle(lease["id"], True))["success"]
    assert len(plugin.send_grants) == 3
    for _ in range(2):
        assert (await plugin.api_settle(lease["id"], sent, "receipt"))["success"]
        assert plugin.send_grants == {("another", plugin.text_key("定稿")): other}
    plugin.engine.state = lambda: {"sleeping": True}
    reply = await plugin.before_send(message={"session_id": "stream", "processed_plain_text": "定稿"})
    assert reply["action"] == "abort"


async def test_grant_cleanup_expires_pending_text_but_allows_late_receipt(plugin):
    plugin.engine.free = lambda *args, **kwargs: (True, "open")
    lease = plugin.engine.reserve("stream")["lease"]
    await plugin.api_authorize(lease["id"], "草稿")
    assert plugin.send_grants
    lease["expires_at"] = plugin.engine.now().isoformat()
    plugin.prune_send_grants()
    assert not plugin.send_grants
    assert (await plugin.api_settle(lease["id"], True, "receipt"))["success"]


async def test_settlement_during_scope_check_cannot_restore_old_grant(plugin):
    plugin.engine.free = lambda *args, **kwargs: (True, "open")
    lease = plugin.engine.reserve("stream")["lease"]

    async def settle_while_checking(**kwargs):
        assert (await plugin.api_settle(lease["id"], False))["success"]
        return True

    plugin.in_scope = settle_while_checking
    assert not (await plugin.api_authorize(lease["id"], "草稿"))["success"]
    assert not plugin.send_grants


@pytest.mark.parametrize("anchor,limit", [("", 25), ("休息", 0)])
async def test_empty_hint_retains_sleep_tool_filter(plugin, anchor, limit):
    plugin.engine.state = lambda *args: {"sleeping": True, "phase": "sleep", "anchor": anchor}
    plugin.config.hint_chars = limit
    original = [{"function": {"name": name}} for name in ["reply", "send_emoji", "smart_fetch"]]
    response = await plugin.planner(session_id="s", items=[], tool_definitions=original)
    assert response["modified_kwargs"]["tool_definitions"] == original[2:]


async def test_service_authorization_is_exact_one_use_and_observation_still_wins(plugin):
    from test_mai_day.config_models import Target

    plugin.engine.state = lambda *args: {"sleeping": True, "phase": "sleep"}
    grant_id = (await plugin.api_service_send("s", "到期提醒"))["data"]["grant_id"]

    def output(stream, text):
        return {
            "session_id": stream,
            "processed_plain_text": text,
            "message_info": {
                "additional_config": {
                    "source_plugin": "zeyr.mai-calendar",
                    "service_output": True,
                    "service_grant_id": grant_id,
                }
            },
        }

    assert (await plugin.before_send(message=output("other", "到期提醒")))["action"] == "abort"
    assert (await plugin.before_send(message=output("s", "别的内容")))["action"] == "abort"
    assert (await plugin.before_send(message=output("s", "到期提醒")))["action"] == "continue"
    assert (await plugin.before_send(message=output("s", "到期提醒")))["action"] == "abort"
    plugin.config.passive_observation_groups = [Target(group_id="observe")]
    await plugin.api_service_send("s", "到期提醒")
    assert (
        await plugin.before_send(
            message={
                "session_id": "s",
                "platform": "qq",
                "message_info": {"group_info": {"group_id": "observe"}},
                "processed_plain_text": "到期提醒",
            }
        )
    )["action"] == "abort"


async def test_service_authorization_expires_and_can_be_revoked(plugin):
    plugin.engine.state = lambda *args: {"sleeping": True, "phase": "sleep"}
    grant = await plugin.api_service_send("s", "响应", source_plugin="zeyr.mai-calendar")
    grant_id = grant["data"]["grant_id"]
    plugin.service_grants[("s", grant_id)]["expires_at"] = plugin.engine.now() - timedelta(seconds=1)
    assert (await plugin.before_send(message={"session_id": "s", "processed_plain_text": "响应"}))[
        "action"
    ] == "abort"
    grant = await plugin.api_service_send("s", "响应", source_plugin="zeyr.mai-calendar")
    await plugin.api_revoke_service_send("s", "响应", grant_id=grant["data"]["grant_id"])
    assert not plugin.service_grants


async def test_parallel_image_grants_are_independent_and_skip_role_activity(plugin):
    plugin.engine.state = lambda *args: {"sleeping": True, "phase": "sleep"}
    assert not (await plugin.api_service_send("s", kind="image"))["success"]
    assert not (await plugin.api_service_send("s", kind="image", image_sha256="123"))["success"]
    first = await plugin.api_service_send("s", kind="image", image_sha256="a" * 64)
    second = await plugin.api_service_send("s", kind="image", image_sha256="b" * 64)

    def output(grant_id, digest):
        return {
            "session_id": "s",
            "processed_plain_text": "[图片]",
            "message_info": {
                "additional_config": {
                    "service_output": True,
                    "source_plugin": "zeyr.mai-insights",
                    "service_grant_id": grant_id,
                    "service_image_sha256": digest,
                }
            },
        }

    for receipt, digest in ((first, "a" * 64), (second, "b" * 64)):
        grant_id = receipt["data"]["grant_id"]
        for wrong in ("", "c" * 64):
            assert (await plugin.before_send(message=output(grant_id, wrong)))["action"] == "abort"
        message = output(grant_id, digest)
        assert (await plugin.before_send(message=message))["action"] == "continue"
        await plugin.after_send(message=message, sent=True)
    assert not plugin.last_bot


async def test_planner_filters_tools_even_when_silence_is_blocked(plugin):
    plugin.engine.state = lambda *args: {"sleeping": True, "phase": "sleep", "anchor": "休息"}

    async def blocked(stream):
        await asyncio.Event().wait()

    plugin.coordination.silence_stream = AsyncMock(side_effect=blocked)
    async with asyncio.timeout(3):
        response = await plugin.planner(
            stream_id="s", items=[], tool_definitions=[{"function": {"name": "send_poke"}}]
        )
    plugin.coordination.silence_stream.assert_awaited_once_with("s")
    assert response["action"] == "continue"
    assert response["modified_kwargs"]["tool_definitions"] == []
    await plugin.stop_background()


async def test_planner_filters_during_slow_lease_write_and_drains_one_job(plugin, tmp_path):
    plugin.engine.state = lambda: {"sleeping": True, "phase": "sleep", "anchor": "睡觉"}
    plugin.store.data["routes"]["s"] = {"platform": "qq", "group_id": "g"}
    plugin.ctx.paths = SimpleNamespace(data_dir=tmp_path)
    plugin.ctx.frequency = SimpleNamespace(get_adjust=AsyncMock(return_value=1.0), set_adjust=AsyncMock())
    lease = plugin.coordination.lease
    await lease.recover(plugin.ctx)
    loop = asyncio.get_running_loop()
    writing, resume = asyncio.Event(), Event()

    def slow_write(data):
        loop.call_soon_threadsafe(writing.set)
        assert resume.wait(3)

    lease.journal._write = slow_write
    request = {"stream_id": "s", "items": [], "tool_definitions": [{"function": {"name": "send_poke"}}]}
    try:
        async with asyncio.timeout(0.5):
            first = await plugin.planner(**request)
        await asyncio.wait_for(writing.wait(), timeout=1)
        pending = plugin.silence_jobs["s"]
        async with asyncio.timeout(0.5):
            second = await plugin.planner(**request)
        assert first["modified_kwargs"]["tool_definitions"] == []
        assert second["modified_kwargs"]["tool_definitions"] == []
        assert plugin.silence_jobs == {"s": pending}
        await asyncio.sleep(0.55)
        assert not pending.done()
    finally:
        resume.set()
        await plugin.on_unload()
    assert pending.done() and not plugin.silence_jobs and not lease.owned
    plugin.ctx.frequency.set_adjust.assert_not_awaited()


async def test_active_routes_are_lru_bounded_before_daily_cleanup(plugin):
    plugin.config.scope.max_tracked_streams = 2
    for stream in ("a", "b", "a", "c"):
        await plugin.observe_message(
            message={"platform": "qq", "session_id": stream, "message_info": {"user_info": {"user_id": "u"}}}
        )
    assert list(plugin.store.data["routes"]) == ["a", "c"]


async def test_receiving_messages_batches_route_persistence(plugin, monkeypatch):
    save = Mock(wraps=plugin.store._write)
    monkeypatch.setattr(plugin.store, "_write", save)
    message = {"platform": "qq", "session_id": "s", "message_info": {"user_info": {"user_id": "u"}}}
    for _ in range(10):
        await plugin.observe_message(message=message)
    save.assert_not_called()
    assert plugin.store.data["routes"]["s"]["human_at"]
    await plugin.flush_state()
    save.assert_called_once()
    await plugin.flush_state()
    save.assert_called_once()
    await plugin.observe_message(message=message)
    await plugin.on_unload()
    assert save.call_count == 2


async def test_unsupported_item_schema_retains_sleep_filter(plugin):
    plugin.engine.state = lambda *args: {"sleeping": True, "phase": "sleep", "anchor": "休息"}
    response = await plugin.planner(
        session_id="s", items=[], item_schema_version=999, tool_definitions=[{"function": {"name": "reply"}}]
    )
    assert response["modified_kwargs"]["tool_definitions"] == []
    assert response["modified_kwargs"]["items"] == []


async def test_service_reply_generation_skips_day_context(plugin):
    result = await plugin.replyer(request_type="plugin.replyer", extra_prompt="原始材料")
    assert result == {"action": "continue"}
