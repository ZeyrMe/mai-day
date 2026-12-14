import asyncio
import importlib
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from conftest import module

Coordination = importlib.import_module(module.__package__ + ".coordination").Coordination
frequency = importlib.import_module(module.__package__ + ".frequency_lease")


def make(tmp_path):
    p = module.Plugin()
    p.set_plugin_config({"plugin": {"config_version": "0.1.0"}, "volatility_level": "fixed"})
    p.store = module.StateFile(tmp_path / "day.json", module.initial_state())
    p.engine = module.Engine(p.config, p.store)
    p.engine.now = lambda: datetime.fromisoformat("2026-11-27T16:00:00+08:00")
    return p


@pytest.mark.parametrize("data", [None, "true", 1, [], {}, {"other": True}, {"released": "false"}])
async def test_only_absence_or_explicit_release_allows_handoff(data):
    ctx = SimpleNamespace(
        api=SimpleNamespace(
            get=AsyncMock(return_value=True), call=AsyncMock(return_value=module.result(data))
        )
    )
    state = await frequency.peer_state(ctx, "state")
    if not data or not isinstance(data, dict):
        assert state is None
    assert not await frequency.yield_peer(ctx, "other", "s")
    ctx.api.call.return_value = module.result({"released": True})
    assert await frequency.yield_peer(ctx, "other", "s")
    ctx.api.get.return_value = None
    assert await frequency.yield_peer(ctx, "other", "s")


@pytest.mark.parametrize("after_delivery", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("reconcile", ["restart", "release", "retry", "foreign"])
async def test_unconfirmed_wake_write_preserves_original_adjustment(
    tmp_path, after_delivery, cancel, reconcile
):
    lease = make(tmp_path).coordination.lease
    current = 0.73
    started = asyncio.Event()

    async def write(stream, value):
        nonlocal current
        if value == 1.05:
            if after_delivery:
                current = value
            started.set()
            if cancel:
                await asyncio.Event().wait()
            raise TimeoutError("not confirmed")
        current = value
        return True

    ctx = SimpleNamespace(
        paths=SimpleNamespace(data_dir=tmp_path),
        frequency=SimpleNamespace(get_adjust=AsyncMock(side_effect=lambda stream: current), set_adjust=write),
    )
    assert await lease.recover(ctx)
    assert await lease.apply(ctx, "group", 0.0)
    pending = asyncio.create_task(lease.apply(ctx, "group", 1.05))
    if cancel:
        await asyncio.wait_for(started.wait(), timeout=2)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    else:
        assert not await pending
    assert current == (1.05 if after_delivery else 0.0)
    if reconcile == "restart":
        lease = type(lease)()
        assert await lease.recover(ctx)
    else:
        if reconcile == "retry":
            assert await lease.apply(ctx, "group", 0.95)
            assert lease.owned["group"] == (0.73, 0.95)
            assert not lease.pending
        if reconcile == "foreign":
            current = 1.2
        assert await lease.release(ctx)
    assert current == (1.2 if reconcile == "foreign" else 0.73)
    assert not lease.owned and not lease.pending
    assert not lease.journal.data["owned"] and not lease.journal.data["pending"]


async def test_legacy_lease_without_pending_writes_is_recoverable(tmp_path):
    lease = make(tmp_path).coordination.lease
    (tmp_path / "frequency-leases.json").write_text('{"schema_version":1,"owned":{"group":[0.8,0]}}')
    ctx = SimpleNamespace(
        paths=SimpleNamespace(data_dir=tmp_path),
        frequency=SimpleNamespace(
            get_adjust=AsyncMock(side_effect=[0, 0.8]), set_adjust=AsyncMock(return_value=True)
        ),
    )
    assert await lease.recover(ctx)
    ctx.frequency.set_adjust.assert_awaited_once_with("group", 0.8)


@pytest.mark.parametrize("only", [None, "a"])
async def test_release_invalidates_only_affected_decisions_and_reclaims_errors(tmp_path, only):
    lease = make(tmp_path).coordination.lease
    read = AsyncMock(return_value=1.0)
    ctx = SimpleNamespace(frequency=SimpleNamespace(get_adjust=read))
    assert await lease.release(ctx)
    lease.owned["a"] = (1.0, 1.0)
    lease.failed("gone", "临时错误")
    first = lease.revision_for("a")
    other = lease.revision_for("b")
    assert await lease.release(ctx, only)
    assert not await lease.apply(ctx, "a", 1.0, revision=first)
    assert await lease.apply(ctx, "b", 1.0, revision=other) is (only is not None)
    if only is not None:
        assert "gone" in lease.errors
        await lease.release(ctx, "gone")
    assert not lease.errors and not lease._warned_at
    assert await lease.release(ctx)
    assert not lease.owned and not lease.pending


async def test_frequency_is_parallel_across_streams_and_serial_per_stream(tmp_path):
    plugin = make(tmp_path)
    lease = plugin.coordination.lease
    blocked, healthy, resume = asyncio.Event(), asyncio.Event(), asyncio.Event()
    values = {"slow": 1.0, "good": 1.0}

    async def read(stream):
        if stream == "slow":
            blocked.set()
            await resume.wait()
        else:
            healthy.set()
        return values[stream]

    async def write(stream, value):
        values[stream] = value
        return True

    ctx = SimpleNamespace(
        paths=SimpleNamespace(data_dir=tmp_path),
        frequency=SimpleNamespace(get_adjust=read, set_adjust=write),
    )
    plugin._set_context(ctx)
    await lease.recover(ctx)
    plugin.store.data["routes"] = {stream: {"group_id": stream} for stream in values}
    lease.failed("old", "不再生效")
    plugin.greeting_retries["old"] = {}
    job = asyncio.create_task(plugin.sync_frequency())
    async with asyncio.timeout(1):
        await blocked.wait()
        await healthy.wait()
    release = asyncio.create_task(lease.release(ctx, "slow"))
    await asyncio.sleep(0)
    assert not release.done() and not job.done()
    resume.set()
    await asyncio.gather(job, release)
    assert not lease.errors and not lease._warned_at and not plugin.greeting_retries
    assert set(lease.owned) == {"good"} and values["slow"] == 1.0
    assert await lease.release(ctx)
    assert values == {"slow": 1.0, "good": 1.0}
    assert not module.StateFile(lease.journal.path, {"schema_version": 1}).data["owned"]


@pytest.fixture
def cold_group(tmp_path, monkeypatch):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(f"{module.__package__}.coordination.time", SimpleNamespace(monotonic=clock))
    plugin = make(tmp_path)
    state = {"sleeping": True, "current_block": {"reply_weight": 0.75}}
    plugin.engine.state = lambda: state
    plugin.store.data["routes"]["cold"] = {"platform": "qq", "group_id": "room"}
    active = {}

    async def adjust(stream, value):
        if stream in active:
            active[stream] = value
        return True

    write = AsyncMock(side_effect=adjust)
    plugin._set_context(
        SimpleNamespace(
            api=SimpleNamespace(get=AsyncMock(return_value=None)),
            frequency=SimpleNamespace(
                get_adjust=AsyncMock(side_effect=lambda stream: active.get(stream, 1.0)), set_adjust=write
            ),
        )
    )
    return SimpleNamespace(plugin=plugin, clock=clock, state=state, active=active, write=write)


async def test_cold_frequency_retries_per_stream_at_capped_deadlines(cold_group):
    plugin = cold_group.plugin
    coordination = plugin.coordination
    await plugin.sync_frequency()
    cold_group.write.assert_awaited_once_with("cold", 0.0)
    assert "cold" in coordination.lease.errors and not coordination.owned
    plugin.store.data["routes"]["other"] = {"platform": "qq", "group_id": "other"}
    cold_group.active["other"] = 0.6
    cold_group.write.reset_mock()
    await plugin.sync_frequency()
    cold_group.write.assert_awaited_once_with("other", 0.0)
    assert coordination.owned == {"other": (0.6, 0.0)}

    delays = (60, 120, 240, 480, 900, 900)
    for attempt, delay in enumerate(delays, start=1):
        cold_group.write.reset_mock()
        cold_group.clock.return_value += delay - 1
        await plugin.sync_frequency()
        cold_group.write.assert_not_awaited()
        assert "cold" in coordination.lease.errors
        if attempt == len(delays):
            cold_group.active["cold"] = 0.8
        cold_group.clock.return_value += 1
        await plugin.sync_frequency()
        cold_group.write.assert_awaited_once_with("cold", 0.0)
    assert coordination.owned["cold"] == (0.8, 0.0)
    assert not coordination.lease.errors and not coordination.frequency_retries


@pytest.mark.parametrize(
    "change,expected",
    [("sleep", 0.0), ("observation", 0.0), ("weight", 0.9), ("seen_at", 0.75), ("message_id", 0.75)],
)
async def test_cold_frequency_rechecks_changed_policy_or_route_immediately(cold_group, change, expected):
    plugin = cold_group.plugin
    cold_group.state["sleeping"] = False
    await plugin.sync_frequency()
    await plugin.sync_frequency()
    cold_group.write.assert_awaited_once_with("cold", 0.75)
    if change == "sleep":
        cold_group.state["sleeping"] = True
    elif change == "observation":
        plugin.config.passive_observation_groups = [
            module.config_models.Target(platform="qq", group_id="room")
        ]
    elif change == "weight":
        cold_group.state["current_block"]["reply_weight"] = 0.9
    else:
        route = plugin.store.data["routes"]["cold"]
        route[change] = plugin.engine.now().isoformat() if change == "seen_at" else "new-message"
    cold_group.write.reset_mock()
    await plugin.sync_frequency()
    cold_group.write.assert_awaited_once_with("cold", expected)


@pytest.mark.parametrize("is_bot", [False, True])
async def test_cold_frequency_inbound_allows_next_tick_after_runtime_creation(cold_group, is_bot):
    plugin = cold_group.plugin
    await plugin.sync_frequency()
    assert "cold" in plugin.coordination.frequency_retries
    cold_group.write.reset_mock()
    await plugin.observe_message(
        message={
            "platform": "qq",
            "session_id": "cold",
            "message_id": "incoming",
            "is_bot": is_bot,
            "message_info": {"group_info": {"group_id": "room"}, "user_info": {"user_id": "speaker"}},
        }
    )
    if not is_bot:
        cold_group.write.assert_awaited_once_with("cold", 0.0)
    assert not plugin.coordination.frequency_retries
    cold_group.active["cold"] = 0.85
    await plugin.sync_frequency()
    assert plugin.coordination.owned["cold"] == (0.85, 0.0)
    assert not plugin.coordination.lease.errors


async def test_explicit_silence_bypasses_cold_frequency_backoff(cold_group):
    plugin = cold_group.plugin
    await plugin.sync_frequency()
    cold_group.active["cold"] = 0.8
    assert await plugin.coordination.silence_stream("cold")
    assert cold_group.active["cold"] == 0.0
    assert not plugin.coordination.frequency_retries


@pytest.mark.parametrize("action", ["evict", "disable"])
async def test_restoring_cold_frequency_clears_errors_and_retries(cold_group, action):
    plugin = cold_group.plugin
    await plugin.sync_frequency()
    assert "cold" in plugin.coordination.frequency_retries
    if action == "evict":
        del plugin.store.data["routes"]["cold"]
    else:
        plugin.config.enabled = False
    await plugin.sync_frequency()
    assert not plugin.coordination.frequency_retries and not plugin.coordination.lease.errors


@pytest.mark.parametrize("pending", [False, True])
async def test_owned_or_unconfirmed_frequency_write_never_backs_off(cold_group, pending):
    plugin = cold_group.plugin
    lease = plugin.coordination.lease
    if pending:
        cold_group.write.side_effect = TimeoutError()
    else:
        lease.owned["cold"] = (0.85, 1.0)
    await plugin.sync_frequency()
    assert "cold" in lease.errors and "cold" in lease.owned
    assert ("cold" in lease.pending) is pending
    assert not plugin.coordination.frequency_retries
    await plugin.sync_frequency()
    assert cold_group.write.await_count == 2


async def test_stale_frequency_revision_does_not_count_as_failed_write(cold_group, monkeypatch):
    plugin = cold_group.plugin
    lease = plugin.coordination.lease
    apply = lease.apply

    async def handoff(ctx, stream, desired, **kwargs):
        await lease.release(ctx, stream)
        return await apply(ctx, stream, desired, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(lease, "apply", handoff)
        await plugin.sync_frequency()
    cold_group.write.assert_not_awaited()
    assert not plugin.coordination.frequency_retries and not lease.errors
    await plugin.sync_frequency()
    cold_group.write.assert_awaited_once_with("cold", 0.0)


def test_block_local_jitter_zero_and_locked_negotiation_cannot_be_overridden(tmp_path):
    p = make(tmp_path)
    p.config.preset = "custom"
    p.config.volatility_level = "chaotic"
    p.config.preset_map["custom"].weekdays = [
        module.Block(
            start="16:00",
            end="17:00",
            title="锚点",
            flexibility="locked",
            negotiable=True,
            max_shift_minutes=30,
        ),
        module.Block(start="17:00", end="18:00", title="可挪", flexibility="soft", max_shift_minutes=0),
    ]
    plan = p.engine.plan(p.engine.calendar_date(p.engine.now()))
    assert plan["blocks"][0]["start"].endswith("16:00:00+08:00")
    assert plan["blocks"][1]["start"].endswith("17:00:00+08:00")
    availability = p.engine.availability("2026-11-27T16:10:00+08:00", "2026-11-27T16:20:00+08:00")
    assert availability["availability"] == "conflict_locked"
    assert (
        p.engine.availability("2026-11-27T17:10:00+08:00", "2026-11-27T17:20:00+08:00")["availability"]
        == "negotiable"
    )


@pytest.mark.parametrize("unwrapped", [False, True])
async def test_catchup_threshold_once_per_sleep_and_never_replyable(tmp_path, unwrapped):
    p = make(tmp_path)
    messages = [
        {"processed_plain_text": f"有效讨论 {i}", "message_info": {"user_info": {"user_id": str(i)}}}
        for i in range(99)
    ]
    ctx = SimpleNamespace(
        message=SimpleNamespace(
            get_by_time_in_chat=AsyncMock(
                return_value=messages if unwrapped else {"success": True, "messages": messages}
            )
        ),
        api=SimpleNamespace(get=AsyncMock(return_value=None)),
        llm=SimpleNamespace(generate=AsyncMock(return_value={"success": True, "response": "爬楼摘要"})),
        maisaka=SimpleNamespace(context=SimpleNamespace(append=AsyncMock(return_value={"success": True}))),
    )
    p._set_context(ctx)
    p.store.data["routes"]["s"] = {"platform": "qq", "group_id": "g", "user_id": "u"}
    await p.coordination.catchup(True, {"sleeping": False})
    await p.coordination.catchup(False, {"sleeping": True})
    await p.coordination.catchup(False, {"sleeping": False})
    assert ctx.llm.generate.await_count == 1
    assert ctx.maisaka.context.append.await_args.kwargs["replyable"] is False
    assert ctx.maisaka.context.append.await_args.kwargs["source_kind"] == "sleep_catchup"


async def test_small_catchup_needs_no_model_and_frequency_restores_only_owned_value(tmp_path):
    p = make(tmp_path)
    p._set_context(
        SimpleNamespace(
            message=SimpleNamespace(
                get_by_time_in_chat=AsyncMock(
                    return_value={"success": True, "messages": [{"processed_plain_text": "一条"}]}
                )
            ),
            api=SimpleNamespace(get=AsyncMock(return_value=None)),
            llm=SimpleNamespace(generate=AsyncMock()),
            frequency=SimpleNamespace(
                get_adjust=AsyncMock(
                    side_effect=[{"success": True, "value": value} for value in (0.4, 1, 1)]
                ),
                set_adjust=AsyncMock(return_value=True),
            ),
        )
    )
    p.store.data["routes"]["s"] = {"platform": "qq", "group_id": "g"}
    await p.coordination.catchup(True, {"sleeping": False})
    await p.coordination.catchup(False, {"sleeping": True})
    p.ctx.llm.generate.assert_not_awaited()
    p.coordination.owned["s"] = (1, 0.4)
    await p.coordination.restore()
    p.ctx.frequency.set_adjust.assert_awaited_once_with("s", 1)
    p.coordination.owned["s"] = (1, 0.3)
    await p.coordination.restore()
    assert p.ctx.frequency.set_adjust.await_count == 1


async def test_nap_transition_never_sends_morning_or_goodnight(tmp_path):
    p = make(tmp_path)
    p.config.good_night_mode = "proactive"
    p._set_context(SimpleNamespace(send=SimpleNamespace(text=AsyncMock())))
    await p.greet({"sleeping": True, "current_block": {"id": "2026-11-27:nap"}}, {"sleeping": False})
    await p.greet({"sleeping": False}, {"sleeping": True, "block_id": "2026-11-27:nap"})
    p.ctx.send.text.assert_not_awaited()


async def test_sleep_silence_zeros_group_even_when_weights_disabled_and_restores_on_wake(tmp_path):
    p = make(tmp_path)
    p.config.preset = "custom"
    p.config.weights.enabled = False
    p.config.sleep_silence = True
    p.config.preset_map["custom"].weekdays = [
        module.Block(start="08:00", end="23:00", title="自由安排", flexibility="open", sleeping=False),
        module.Block(start="23:00", end="08:00", title="睡觉", flexibility="soft", sleeping=True),
    ]
    current = {"val": 0.7}

    async def get_adjust(stream):
        return {"success": True, "value": current["val"]}

    async def set_adjust(stream, value):
        current["val"] = value
        return True

    p._set_context(
        SimpleNamespace(
            api=SimpleNamespace(get=AsyncMock(return_value=None)),
            frequency=SimpleNamespace(
                get_adjust=AsyncMock(side_effect=get_adjust),
                set_adjust=AsyncMock(side_effect=set_adjust),
            ),
        )
    )
    p.store.data["routes"]["g_stream"] = {"platform": "qq", "group_id": "1001", "user_id": "u1"}
    p.store.data["routes"]["p_stream"] = {"platform": "qq", "group_id": "", "user_id": "u2"}

    p.engine.now = lambda: datetime.fromisoformat("2026-11-28T01:00:00+08:00")
    await p.coordination.frequency()
    assert current["val"] == 0.0
    p.ctx.frequency.set_adjust.assert_awaited_once_with("g_stream", 0.0)

    p.engine.now = lambda: datetime.fromisoformat("2026-11-28T10:00:00+08:00")
    await p.coordination.frequency()
    assert current["val"] == 0.7


async def test_observation_group_always_silenced_and_cold_start_message_silences_immediately(tmp_path):
    p = make(tmp_path)
    p.config.preset = "custom"
    p.config.weights.enabled = False
    p.config.sleep_silence = True
    p.config.passive_observation_groups = [module.config_models.Target(platform="qq", group_id="obs1")]
    p.config.preset_map["custom"].weekdays = [
        module.Block(start="08:00", end="23:00", title="自由安排", flexibility="open", sleeping=False),
        module.Block(start="23:00", end="08:00", title="睡觉", flexibility="soft", sleeping=True),
    ]
    p._set_context(
        SimpleNamespace(
            api=AsyncMock(get=AsyncMock(return_value=None)),
            frequency=SimpleNamespace(
                get_adjust=AsyncMock(return_value={"success": True, "value": 0.5}),
                set_adjust=AsyncMock(return_value={"success": True}),
            ),
        )
    )
    # Daytime observation group gets zeroed cleanly.
    p.engine.now = lambda: datetime.fromisoformat("2026-11-28T10:00:00+08:00")
    p.store.data["routes"]["obs_stream"] = {"platform": "qq", "group_id": "obs1", "user_id": "u1"}
    await p.coordination.frequency()
    p.ctx.frequency.set_adjust.assert_awaited_with("obs_stream", 0.0)

    # Cold-start first incoming group message during sleep triggers immediate silence_stream.
    p.engine.now = lambda: datetime.fromisoformat("2026-11-28T01:30:00+08:00")
    msg = {
        "platform": "qq",
        "session_id": "cold_stream",
        "message_id": "m1",
        "message_info": {"group_info": {"group_id": "2002"}, "user_info": {"user_id": "u3"}},
    }
    await p.observe_message(message=msg)
    p.ctx.frequency.set_adjust.assert_any_await("cold_stream", 0.0)


async def test_low_energy_without_text_still_reduces_frequency_on_fixed_schedule(tmp_path):
    p = make(tmp_path)
    p.engine.now = lambda: datetime.fromisoformat("2026-11-27T14:00:00+08:00")
    p.config.low_energy.enabled = True
    p.config.low_energy.weight = 0.5
    p.config.low_energy.hint = ""
    current = {"value": 1.0}

    async def set_adjust(stream, value):
        current["value"] = value
        return True

    p._set_context(
        SimpleNamespace(
            api=SimpleNamespace(get=AsyncMock(return_value=None)),
            frequency=SimpleNamespace(
                get_adjust=AsyncMock(side_effect=lambda _: {"success": True, "value": current["value"]}),
                set_adjust=AsyncMock(side_effect=set_adjust),
            ),
        )
    )
    p.store.data["routes"]["s"] = {"platform": "qq", "group_id": "g"}
    await p.coordination.frequency()
    assert current["value"] == pytest.approx(p.config.weights.locked * 0.5)
    p.config.low_energy.enabled = False
    await p.coordination.frequency()
    assert current["value"] == pytest.approx(p.config.weights.locked)


async def test_private_routes_do_not_invalidate_pending_adjustments_and_removed_routes_restore(tmp_path):
    plugin = make(tmp_path)
    plugin._set_context(SimpleNamespace())
    plugin.store.data["routes"]["private"] = {"user_id": "123"}
    plugin.coordination.owned["gone"] = (0.75, 0.0)
    plugin.coordination.lease.release = AsyncMock()
    await plugin.sync_frequency()
    plugin.coordination.lease.release.assert_awaited_once_with(plugin.ctx, "gone")


@pytest.mark.parametrize("change", ["sleep", "observation", "replace", "exclude"])
async def test_pending_weight_cannot_override_new_silence_or_replaced_route(tmp_path, change):
    plugin = make(tmp_path)
    routes = plugin.store.data["routes"]
    routes["s"] = {"platform": "qq", "group_id": "g"}
    state = {"sleeping": False, "current_block": {"reply_weight": 1.05}}
    plugin.engine.state = lambda: state
    writes = []

    async def call(name, **kwargs):
        if change == "replace":
            routes["s"] = dict(routes["s"])
        elif change == "exclude":
            plugin.set_group_scope_override("qq", "g", "exclude")
        else:
            if change == "sleep":
                state["sleeping"] = True
            else:
                plugin.observation_peers.add(("qq", "g"))
            await plugin.coordination.silence_stream("s")
        return module.result({"weight": 1.0})

    async def write(stream, value):
        writes.append(value)
        return True

    plugin._set_context(
        SimpleNamespace(
            api=SimpleNamespace(
                get=AsyncMock(side_effect=lambda name, **kwargs: name.endswith("get_chat_weight")),
                call=AsyncMock(side_effect=call),
            ),
            frequency=SimpleNamespace(
                get_adjust=AsyncMock(side_effect=lambda stream: writes[-1] if writes else 0.8),
                set_adjust=write,
            ),
        )
    )
    await plugin.sync_frequency()
    plugin.ctx.api.call.assert_awaited_once()
    assert not plugin.coordination.lease.errors
    if change in ("sleep", "observation"):
        assert writes == [0.0] and plugin.coordination.owned["s"] == (0.8, 0.0)
    else:
        assert not writes and not plugin.coordination.owned


async def test_silence_rechecks_sleep_after_scope_lookup(tmp_path):
    plugin = make(tmp_path)
    plugin.store.data["routes"]["s"] = {"platform": "qq", "group_id": "g"}
    state = {"sleeping": True}
    plugin.engine.state = lambda: state

    async def wake(*args):
        state["sleeping"] = False
        return True

    plugin.target_in_scope = wake
    plugin.coordination._apply_adjust = AsyncMock(return_value=True)
    assert not await plugin.coordination.silence_stream("s")
    plugin.coordination._apply_adjust.assert_not_awaited()


async def test_catchup_retries_failed_stream_only_after_backoff_and_stops(tmp_path):
    plugin = make(tmp_path)
    now = plugin.engine.now()
    plugin.engine.now = lambda: now
    plugin.store.data["routes"] = {name: {"platform": "qq", "group_id": name} for name in ("bad", "good")}
    history = AsyncMock(side_effect=[RuntimeError(), [], RuntimeError(), RuntimeError(), RuntimeError()])
    plugin._set_context(SimpleNamespace(message=SimpleNamespace(get_by_time_in_chat=history), logger=Mock()))
    await plugin.coordination.catchup(True, None)
    await plugin.coordination.catchup(False, {"sleeping": True})
    assert history.await_count == 2
    assert plugin.store.data["catchup_pending"]
    plugin.store = module.StateFile(plugin.store.path, module.initial_state())
    for minutes in (1, 2, 4):
        now += timedelta(minutes=minutes, seconds=-1)
        count = history.await_count
        await plugin.coordination.catchup(False, None)
        assert history.await_count == count
        now += timedelta(seconds=1)
        await plugin.coordination.catchup(False, None)
        assert history.await_count == count + 1
    assert [call.args[0] for call in history.await_args_list] == ["bad", "good", "bad", "bad", "bad"]
    assert not plugin.store.data["catchup_pending"]


@pytest.mark.parametrize("stage", ["generate", "replace", "exclude", "append", "cancel"])
async def test_catchup_does_not_retry_expired_routes_or_lose_successful_inserts(tmp_path, stage):
    plugin = make(tmp_path)
    routes = plugin.store.data["routes"]
    routes["s"] = {"platform": "qq", "group_id": "g"}
    started = asyncio.Event()

    async def evict():
        routes.pop("s")
        await plugin.sync_frequency()

    async def generate(*args, **kwargs):
        if stage == "cancel":
            started.set()
            await asyncio.Event().wait()
        elif stage == "generate":
            await evict()
        elif stage == "replace":
            routes["s"] = dict(routes["s"])
        elif stage == "exclude":
            plugin.set_group_scope_override("qq", "g", "exclude")
        return {"success": True, "text": "约好聚餐"}

    async def insert(*args, **kwargs):
        if stage == "append":
            await evict()
        return {"success": True}

    history = AsyncMock(return_value=[{"processed_plain_text": "一起聚餐"}] * 99)
    append = AsyncMock(side_effect=insert)
    plugin._set_context(
        SimpleNamespace(
            message=SimpleNamespace(get_by_time_in_chat=history),
            llm=SimpleNamespace(generate=generate),
            maisaka=SimpleNamespace(context=SimpleNamespace(append=append)),
            logger=Mock(),
        )
    )
    await plugin.coordination.catchup(True, None)
    job = asyncio.create_task(plugin.coordination.catchup(False, {"sleeping": True}))
    if stage == "cancel":
        await asyncio.wait_for(started.wait(), timeout=2)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert plugin.store.data["catchup_pending"]
    else:
        await job
        assert not plugin.store.data["catchup_pending"]
    if stage == "append":
        append.assert_awaited_once()
        key = f"s:{plugin.store.data['sleep_started_at']}"
        assert plugin.store.data["catchup_done"][key]["messages_read"] == 99
    else:
        append.assert_not_awaited()
        assert not plugin.store.data["catchup_done"]
    assert not plugin.coordination.summaries and not plugin.coordination.status
    assert not plugin.store.data["catchup_retries"]
    plugin.ctx.logger.warning.assert_not_called()


async def test_greeting_reuses_generated_text_after_failed_send_and_does_not_block_peers(tmp_path):
    plugin = make(tmp_path)
    now = plugin.engine.now()
    plugin.engine.now = lambda: now
    plugin.config.good_morning_mode = "proactive"
    plugin.config.targets = [module.config_models.Target(group_id=name) for name in ("1000", "1001")]
    plugin.store.data["routes"] = {
        name: {"platform": "qq", "group_id": name, "human_at": now.isoformat()} for name in ("1000", "1001")
    }
    send = AsyncMock(side_effect=[RuntimeError(), True, True])
    generate = AsyncMock(return_value={"success": True, "text": "早呀"})
    plugin._set_context(
        SimpleNamespace(
            maisaka=SimpleNamespace(reply=SimpleNamespace(generate=generate)),
            send=SimpleNamespace(text=send),
            logger=Mock(),
        )
    )
    state = plugin.engine.state()
    await plugin.greet(state, {"sleeping": True})
    assert "1001" in plugin.store.data["shared_at"] and "1000" in plugin.greeting_retries
    await plugin.greet(state, state)
    assert send.await_count == 2
    now += timedelta(minutes=1)
    await plugin.greet(state, state)
    assert send.await_count == 3 and generate.await_count == 2
    assert not plugin.greeting_retries and "1000" in plugin.store.data["shared_at"]


async def test_tick_syncs_once_without_waiting_for_model_and_cancels_background_work(tmp_path, monkeypatch):
    plugin = make(tmp_path)
    plugin._set_context(SimpleNamespace(logger=Mock()))
    plugin.prepare_day = AsyncMock(side_effect=asyncio.Event().wait)
    plugin.sync_frequency = AsyncMock()
    plugin.backfill_stories = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=[None, asyncio.CancelledError()]))
    with pytest.raises(asyncio.CancelledError):
        await plugin.loop()
    plugin.sync_frequency.assert_awaited_once()
    pending = plugin.background_jobs["prepare"]
    await plugin.on_unload()
    assert pending.cancelled()


async def test_first_transition_waits_for_workday_skeleton_but_not_model(tmp_path, monkeypatch):
    plugin = make(tmp_path)
    plugin.config.preset = "custom"
    plugin.config.daily_polish.enabled = True
    week = plugin.config.preset_map["custom"]
    week.weekdays = [module.Block(start="15:00", end="17:00", title="睡觉", sleeping=True)]
    week.weekend = [module.Block(start="15:00", end="17:00", title="散步", sleeping=False)]
    assert plugin.engine.state()["sleeping"]
    plugin.store.data["last_state"] = {"sleeping": False}
    waiting = asyncio.Event()

    async def call(name, **kwargs):
        if name.endswith("get_day_context"):
            return module.result({"is_workday": False, "valid": True})
        return module.result({"items": []})

    async def slow_model(*args, **kwargs):
        waiting.set()
        await asyncio.Event().wait()

    async def tick(seconds):
        if seconds != 3:
            await asyncio.wait_for(waiting.wait(), timeout=2)
            raise asyncio.CancelledError

    plugin._set_context(
        SimpleNamespace(
            api=SimpleNamespace(get=AsyncMock(return_value=True), call=call),
            llm=SimpleNamespace(generate=slow_model),
            logger=Mock(),
        )
    )
    observed = []
    plugin.sync_frequency = AsyncMock(side_effect=lambda: observed.append(plugin.engine.state()["sleeping"]))
    plugin.greet = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", tick)
    async with asyncio.timeout(3):
        with pytest.raises(asyncio.CancelledError):
            await plugin.loop()
    assert observed == [False]
    assert not plugin.store.data["last_state"]["sleeping"]
    assert not any(event["kind"] == "sleep" for event in plugin.store.data["events"])
    plugin.greet.assert_not_awaited()
    await plugin.on_unload()


async def test_slow_greeting_does_not_delay_peer_or_survive_unload(tmp_path):
    plugin = make(tmp_path)
    plugin.config.good_morning_mode = "proactive"
    plugin.config.targets = [module.config_models.Target(group_id=name) for name in ("1000", "1001")]
    plugin.store.data["routes"] = {
        name: {"platform": "qq", "group_id": name, "human_at": plugin.engine.now().isoformat()}
        for name in ("1000", "1001")
    }
    sent = asyncio.Event()

    async def generate(stream, **kwargs):
        if stream == "1000":
            await asyncio.Event().wait()
        return {"success": True, "text": "早呀"}

    async def send(text, stream, **kwargs):
        sent.set()
        return True

    plugin._set_context(
        SimpleNamespace(
            maisaka=SimpleNamespace(reply=SimpleNamespace(generate=generate)),
            send=SimpleNamespace(text=send),
            logger=Mock(),
        )
    )
    plugin.schedule_background("greeting", plugin.greet, plugin.engine.state(), {"sleeping": True})
    await asyncio.wait_for(sent.wait(), timeout=2)
    assert not plugin.background_jobs["greeting"].done()
    await plugin.on_unload()
    assert set(plugin.store.data["shared_at"]) == {"1001"}
    assert not plugin.store.data["leases"] and not plugin.background_jobs and not plugin.greeting_retries


async def test_retrying_card_insert_reuses_summary_and_history(tmp_path):
    plugin = make(tmp_path)
    now = plugin.engine.now()
    plugin.engine.now = lambda: now
    plugin.store.data["routes"] = {"s": {"platform": "qq", "group_id": "1000"}}
    history = AsyncMock(return_value=[{"processed_plain_text": "去聚餐"}] * 99)
    generate = AsyncMock(return_value={"success": True, "text": "约好聚餐"})
    append = AsyncMock(side_effect=[TimeoutError(), {"success": True}])
    plugin._set_context(
        SimpleNamespace(
            message=SimpleNamespace(get_by_time_in_chat=history),
            llm=SimpleNamespace(generate=generate),
            maisaka=SimpleNamespace(context=SimpleNamespace(append=append)),
            logger=Mock(),
        )
    )
    await plugin.coordination.catchup(True, None)
    await plugin.coordination.catchup(False, {"sleeping": True})
    assert plugin.store.data["catchup_pending"]
    now += timedelta(minutes=1)
    await plugin.coordination.catchup(False, None)
    assert not plugin.store.data["catchup_pending"] and not plugin.coordination.summaries
    history.assert_awaited_once()
    generate.assert_awaited_once()
    assert append.await_count == 2
