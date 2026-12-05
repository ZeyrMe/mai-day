import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import module


def make(tmp_path):
    p = module.Plugin()
    p.set_plugin_config({"plugin": {"config_version": "0.2.0"}, "enabled": True, "volatility_level": "fixed"})
    p.store = module.StateFile(tmp_path / "life.json", module.initial_state())
    p.engine = module.Engine(p.config, p.store)
    p.engine.now = lambda: datetime.fromisoformat("2026-12-01T18:00:00+08:00")
    p._set_context(
        SimpleNamespace(
            api=SimpleNamespace(get=AsyncMock(return_value=None)),
            config=SimpleNamespace(get=AsyncMock(return_value={"value": "好奇而平实"})),
            llm=SimpleNamespace(
                generate=AsyncMock(
                    return_value={"success": True, "response": '{"summary":"下午整理了一会儿东西。"}'}
                )
            ),
            logger=SimpleNamespace(warning=lambda *args: None),
        )
    )
    return p


def block(minutes=60):
    end = datetime.fromisoformat("2026-12-01T17:00:00+08:00")
    return {
        "id": "2026-12-01:story",
        "start": (end - timedelta(minutes=minutes)).isoformat(),
        "end": end.isoformat(),
        "title": "自由安排",
        "intent": "收拾桌面",
        "sleeping": False,
        "flexibility": "open",
    }


async def test_auto_generation_is_opt_in_and_default_template_executes(tmp_path):
    p = make(tmp_path)
    assert not p.config.daily_polish.enabled
    assert not p.config.story_backfill.enabled
    p.engine.event("block_end", "", p.engine.now(), block=block())
    await p.backfill_stories()
    p.ctx.llm.generate.assert_not_awaited()
    p.config.story_backfill.enabled = True
    await p.backfill_stories()
    p.ctx.llm.generate.assert_awaited_once()
    assert p.recent_stories()[0]["summary"] == "下午整理了一会儿东西。"
    assert "收拾桌面" in p.ctx.llm.generate.call_args.args[0]
    await p.backfill_stories()
    assert p.ctx.llm.generate.await_count == 1
    reloaded = module.StateFile(p.store.path, module.initial_state())
    assert reloaded.data["block_stories"] == p.store.data["block_stories"]


@pytest.mark.parametrize("minutes,sleeping", [(44, False), (60, True)])
async def test_short_and_sleep_blocks_do_not_generate(tmp_path, minutes, sleeping):
    p = make(tmp_path)
    p.config.story_backfill.enabled = True
    b = {**block(minutes), "sleeping": sleeping}
    p.engine.event("block_end", "", p.engine.now(), block=b)
    await p.backfill_stories()
    p.ctx.llm.generate.assert_not_awaited()


async def test_user_edit_wins_during_generation_and_after_restart(tmp_path):
    p = make(tmp_path)
    b = block()
    started, resume = asyncio.Event(), asyncio.Event()

    async def generate(*args, **kwargs):
        started.set()
        await resume.wait()
        return {"response": '{"summary":"模型版本"}'}

    p.ctx.llm.generate = generate
    task = asyncio.create_task(p.generate_block_story(b))
    await started.wait()
    p.store.data["block_stories"][b["id"]] = {**b, "summary": "人工版本", "locked_by_user": True}
    await p.store.commit()
    resume.set()
    assert (await task)["summary"] == "人工版本"
    p.store = module.StateFile(p.store.path, module.initial_state())
    with pytest.raises(ValueError, match="锁定"):
        await p.generate_block_story(b)


@pytest.mark.parametrize(
    "response",
    [
        "[]",
        '{"summary":123}',
        '{"summary":""}',
        "not JSON",
        '```json\n{"summary":"截断"}',
        '```json\n{"summary":"正文"}\n```\n解释',
        '```json\n{"summary":"第一块"}\n```\n```json\n{}\n```',
    ],
)
async def test_invalid_model_output_preserves_existing_story(tmp_path, response):
    p = make(tmp_path)
    p.ctx.llm.generate.return_value = {"response": response}
    with pytest.raises((ValueError, TypeError)):
        await p.generate_block_story(block())
    assert not p.store.data["block_stories"]


async def test_fenced_json_and_long_summary_truncate_gracefully(tmp_path, json_wrap):
    p = make(tmp_path)
    long_text = "下午认真把桌面收拾得整整齐齐，还顺手冲了一杯热咖啡。" + "顺便翻了翻书架上的旧笔记。" * 6
    p.ctx.llm.generate.return_value = {
        "response": json_wrap(json.dumps({"summary": long_text, "mood": "悠闲"}, ensure_ascii=False))
    }
    story = await p.generate_block_story(block())
    assert 1 <= len(story["summary"]) <= 80
    assert story["mood"] == "悠闲"


async def test_panel_self_note_is_included_while_chat_note_stays_private(tmp_path):
    p = make(tmp_path)
    at = datetime.fromisoformat("2026-12-01T16:30:00+08:00")
    p.engine.event("self_note", "买了一杯热拿铁", at, source="panel")
    p.engine.event("self_note", "群里聊的私密梗", at, source="day", stream_id="other-chat")
    await p.generate_block_story(block())
    prompt = p.ctx.llm.generate.call_args.args[0]
    assert "买了一杯热拿铁" in prompt
    assert "群里聊的私密梗" not in prompt and "other-chat" not in prompt


async def test_background_only_uses_public_profile_and_no_private_chat_text(tmp_path):
    p = make(tmp_path)
    p.ctx.api.get.return_value = True
    p.ctx.api.call = AsyncMock(
        return_value=module.result(
            {
                "entries": [
                    {"key": "公开", "value": "可用", "status": "public"},
                    {"key": "隐私", "value": "秘密", "status": "private"},
                    {"key": "兜着", "value": "尚未解锁", "status": "withheld"},
                ]
            }
        )
    )
    p.engine.event(
        "self_note",
        "来自另一个群的秘密",
        datetime.fromisoformat("2026-12-01T16:30:00+08:00"),
        stream_id="private-stream",
    )
    await p.generate_block_story(block())
    prompt = p.ctx.llm.generate.call_args.args[0]
    assert "好奇而平实" in prompt and "可用" in prompt
    assert "秘密" not in prompt and "尚未解锁" not in prompt and "private-stream" not in prompt


async def test_daily_intents_preserve_titles_times_and_generate_once(tmp_path, json_wrap):
    p = make(tmp_path)
    p.config.daily_polish.enabled = True
    original = p.engine.draft(p.engine.now().date())
    intents = {row["id"]: "今天慢慢完成" for row in original["blocks"]}
    p.ctx.llm.generate.return_value = {"response": json_wrap(json.dumps(intents))}
    await p.prepare_day()
    plan = p.store.data["plans"]["2026-12-01"]
    assert [(r["title"], r["start"], r["end"], r["flexibility"]) for r in plan["blocks"]] == [
        (r["title"], r["start"], r["end"], r["flexibility"]) for r in original["blocks"]
    ]
    assert all(("intent" in r) == (not r["sleeping"]) for r in plan["blocks"])
    assert all(r["intent"] == "今天慢慢完成" for r in plan["blocks"] if not r["sleeping"])
    await p.store.commit()
    p.store = module.StateFile(p.store.path, module.initial_state())
    p.engine.store = p.store
    await p.prepare_day()
    p.ctx.llm.generate.assert_awaited_once()


async def test_background_accepts_sdk_unwrapped_config_value(tmp_path):
    p = make(tmp_path)
    p.ctx.config.get.return_value = "SDK解包后的人设"
    assert (await p.narrative_background())["host_personality"] == "SDK解包后的人设"


def test_transition_retains_finished_block_for_backfill(tmp_path):
    p = make(tmp_path)
    before = p.engine.now() - timedelta(hours=3)
    p.engine.transition(before)
    p.engine.transition(p.engine.now())
    ended = [row for row in p.store.data["events"] if row["kind"] == "block_end"]
    assert ended and ended[0]["block"]["start"]
