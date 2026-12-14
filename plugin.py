from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import json
import re
import uuid
from datetime import date, timedelta

from maibot_sdk import API, Command, HookHandler, MaiBotPlugin, Tool
from maibot_sdk.config_widgets import ConfigWidget, ConfigWidgetState
from maibot_sdk.types import HookOrder, ToolParameterInfo

from .config_models import Block, Config, Week, presets
from .coordination import Coordination, backoff, run_routes
from .ecosystem import ChatIdentity, EcosystemMixin
from .engine import Engine, initial_state, parse
from .narrative import NarrativeMixin, parse_json_object
from .runtime import (
    StateFile,
    confirmed_api,
    identity,
    inject,
    optional_api,
    render,
    result,
    send_receipt,
    send_succeeded,
)

SERVICE_OUTPUT_PLUGINS = {
    "zeyr.deep-extract",
    "zeyr.mai-insights",
    "zeyr.mai-calendar",
    "zeyr.mai-circle",
    "zeyr.mai-day",
    "zeyr.mai-profile",
    "zeyr.better-search",
}


class Plugin(NarrativeMixin, EcosystemMixin, MaiBotPlugin):
    config_model = Config
    setup_hint = "请先选择符合人设的作息模板（学生党、上班族、夜猫子或自定义），再开启「启用生活状态」。"
    config_widgets = EcosystemMixin.config_widgets + [
        ConfigWidget(id="wake_now", kind="action", label="临时唤醒"),
        ConfigWidget(id="catchup_status", kind="status", label="消息回顾与频率状态"),
        ConfigWidget(id="render_timeline", kind="action", label="刷新今日时间线图"),
        ConfigWidget(
            id="regenerate_plan",
            kind="action",
            label="刷新今日未来软安排",
            confirmation="保留已发生部分和刚性约定，重新投影未来软安排，继续？",
        ),
    ]

    def __init__(self):
        super().__init__()
        self.engine = None
        self.task = None
        self.last_bot = {}
        self.send_grants = {}
        self.service_grants = {}
        self.greeting_retries = {}
        self.background_jobs = {}
        self.silence_jobs = {}
        self.observation_peers = set()
        self.observation_checks = {}
        self.prepare_lock = asyncio.Lock()
        self.frequency_lock = asyncio.Lock()
        self.state_dirty = False
        self.coordination = Coordination(self)
        self.timeline_image = None
        self.widget_task = None
        self.own_user_id = ""
        self.story_task = None
        self.story_jobs: dict[str, asyncio.Task] = {}
        self.story_job_errors: dict[str, str] = {}

    def daily_polish_enabled(self) -> bool:
        overrides = self.engine.runtime_overrides() if self.engine else {}
        if isinstance(overrides.get("daily_polish_enabled"), bool):
            return bool(overrides["daily_polish_enabled"])
        return bool(self.config.daily_polish.enabled)

    def story_backfill_enabled(self) -> bool:
        overrides = self.engine.runtime_overrides() if self.engine else {}
        if isinstance(overrides.get("story_backfill_enabled"), bool):
            return bool(overrides["story_backfill_enabled"])
        return bool(self.config.story_backfill.enabled)

    def effective_observation_groups(self) -> list[dict]:
        items: dict[tuple[str, str], dict] = {}
        for row in self.config.passive_observation_groups:
            if row.group_id:
                items[(row.platform, row.group_id)] = row.model_dump()
        overrides = self.engine.runtime_overrides().get("observation_overrides", {}) if self.engine else {}
        if isinstance(overrides, dict):
            for raw_key, enabled in overrides.items():
                if ":" not in raw_key:
                    continue
                platform, group_id = raw_key.split(":", 1)
                if not group_id:
                    continue
                if enabled:
                    items[(platform, group_id)] = {"platform": platform, "group_id": group_id}
                else:
                    items.pop((platform, group_id), None)
        return list(items.values())

    async def _run_story_job(self, block: dict):
        key = block["id"]
        try:
            await self.generate_block_story(block)
            self.story_job_errors.pop(key, None)
        except Exception as exc:
            self.story_job_errors[key] = str(exc)[:120] or type(exc).__name__
            self.ctx.logger.warning("面板手动补写阶段故事失败：%s", exc)
        finally:
            self.story_jobs.pop(key, None)

    def console_text(self):
        if not self.config.enabled:
            return self.setup_hint
        preset_labels = {
            "student": "学生党",
            "worker": "上班族",
            "night_owl": "夜猫子",
            "relaxed": "松弛宅家",
            "custom": "自定义",
        }
        vol_labels = {"fixed": "固定不变", "calm": "微幅起伏", "natural": "自然真人感", "chaotic": "随性跳脱"}
        last = (self.store.data.get("last_state") or {}) if self.engine else {}
        phase = "睡觉静默中" if last.get("sleeping") else "清醒在线"
        title = last.get("title") or "暂未初始化"
        debt = int(round(self.store.data.get("sleep_debt_minutes", 0))) if self.engine else 0
        active_preset = self.engine.active_preset() if self.engine else self.config.preset
        return (
            f"作息模板：{preset_labels.get(active_preset, active_preset)} · 波动感：{vol_labels.get(self.config.volatility_level, self.config.volatility_level)}\n"
            f"当下状态：{phase}（正在「{title}」） · 昨晚累积睡眠债：{debt} 分钟\n"
            "睡眠时仍会触发一次规划调用；第三方插件的直接戳人与贴表情不在本插件范围内。"
        )

    async def on_load(self):
        self.store = StateFile(self.ctx.paths.data_dir / "life.json", initial_state())
        self.engine = Engine(self.config, self.store)
        self.engine.prune_routes(self.engine.now())
        await self.coordination.lease.recover(self.ctx)
        repaired = self.engine.repair_sleep_overlays()
        if repaired:
            self.ctx.logger.warning(
                "已修复 %d 条异常延睡覆盖，原值保留在生活事件中：%s", len(repaired), repaired
            )
            await self.store.flush()
        with contextlib.suppress(Exception):
            response = await self.ctx.config.get("bot.qq_account", "")
            self.own_user_id = (
                str(response.get("value") or "") if isinstance(response, dict) else str(response or "")
            )

        key = self.engine.calendar_date(self.engine.now()).isoformat()
        if self.config.enabled and key in self.store.data["plans"]:
            state, previous = self.engine.transition()
            await self.coordination.catchup(state["sleeping"], previous, process=False)
        self.task = asyncio.create_task(self.loop(), name="zeyr-mai-day")

    async def on_unload(self):
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
        await self.stop_background()
        for job in list(self.story_jobs.values()):
            job.cancel()
        if self.story_jobs:
            await asyncio.gather(*list(self.story_jobs.values()), return_exceptions=True)
        if self.story_task:
            self.story_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.story_task
        if self.widget_task:
            self.widget_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.widget_task
        await self.coordination.restore()
        await self.flush_state()
        self.send_grants.clear()
        self.service_grants.clear()

    async def on_config_update(self, scope, config_data, version):
        if scope == "self" and self.engine:
            self.engine.config = self.config
            self.engine.zone = __import__("zoneinfo").ZoneInfo(self.config.timezone)
            self.engine.invalidate_schedule()
            await self.stop_background()
            if not self.config.enabled:
                await self.sync_frequency()

    async def prepare_schedule(self):
        now = self.engine.now()
        day = self.engine.calendar_date(now)
        key = day.isoformat()
        yesterday = day - timedelta(days=1)
        plans = self.store.data["plans"]
        lookups = [
            optional_api(self.ctx, "zeyr.mai-calendar.get_day_context", date=key),
            optional_api(
                self.ctx,
                "zeyr.mai-calendar.get_schedulable_todos",
                date=yesterday.isoformat(),
                days=9,
            ),
        ]
        if key not in plans and yesterday.isoformat() not in plans:
            lookups.append(
                optional_api(self.ctx, "zeyr.mai-calendar.get_day_context", date=yesterday.isoformat())
            )
        context, todos, *prior = await asyncio.gather(*lookups)
        if self.engine.calendar_date(self.engine.now()) != day or not self.config.enabled:
            return None
        if prior and prior[0] and yesterday.isoformat() not in plans:
            plans[yesterday.isoformat()] = self.engine.draft(yesterday, prior[0])
            self.engine.invalidate_schedule()
            self.store.mark_dirty()
        new = key not in plans
        if todos is not None:
            self.engine.sync_calendar(todos.get("items", []), now)
        if not new and self.store.data["plans"][key].get("calendar_pending") and context is not None:
            previous = self.store.data["plans"][key]
            if not any(parse(row["start"]) <= now for row in previous["blocks"]):
                self.store.data["plans"].pop(key)
                new = True
            else:
                previous["calendar"] = context
                previous.pop("calendar_pending", None)
                self.store.mark_dirty()
        if new:
            plan = self.engine.draft(day, context)
            plan["calendar_pending"] = context is None
            plans[key] = plan
            self.engine.invalidate_schedule()
            self.store.mark_dirty()
            return plan
        return None

    async def prepare_day(self):
        async with self.prepare_lock:
            day = self.engine.calendar_date(self.engine.now())
            key = day.isoformat()
            plan = self.store.data["plans"].get(key)
            if not plan or "routine" in plan:
                plan = await self.prepare_schedule()
            if not plan:
                return
            context = plan.get("calendar", {})
            routine = await optional_api(self.ctx, "zeyr.mai-profile.get_snapshot", topic="routine")
            plan["routine"] = (routine or {}).get("entries", [])
            if self.daily_polish_enabled() and not plan.get("polish_attempted"):
                plan["polish_attempted"] = True
                # Persist the attempt before awaiting: restarts cannot repeat today's model call.
                await self.store.commit()
                try:
                    background = await self.narrative_background()
                    since = (day - timedelta(days=2)).isoformat()
                    history = {
                        "intents": [
                            self.sanitize_projection(row)
                            for stamp, previous in sorted(self.store.data["plans"].items())
                            if since <= stamp < key
                            for row in previous["blocks"]
                            if row.get("intent")
                        ],
                        "stories": [
                            row
                            for row in self.store.data.get("block_stories", {}).values()
                            if since <= row.get("end", "")[:10] < key
                        ],
                    }
                    async with asyncio.timeout(self.config.daily_polish.timeout_seconds):
                        response = await self.ctx.llm.generate(
                            render(
                                self.config.daily_polish.instruction,
                                material=json.dumps(
                                    {
                                        "plan": plan,
                                        "background": background,
                                        "day_kind": self.day_kind(day, context or {}),
                                        "history": history,
                                        "calendar": self.narrative_calendar(context),
                                        "appointments": [
                                            self.sanitize_projection(row)
                                            for row in self.store.data.get("calendar_todos", {}).values()
                                        ],
                                        "mood_hint": self.config.daily_polish.mood_hint,
                                        "min_split_minutes": self.config.daily_polish.min_split_minutes,
                                        "min_segment_minutes": self.config.daily_polish.min_segment_minutes,
                                    },
                                    ensure_ascii=False,
                                ),
                            ),
                            model=self.config.daily_polish.model_task,
                        )
                    titles = parse_json_object(response.get("response") or response.get("text") or "")
                    self.polish_open_blocks(plan, titles)
                except Exception:
                    self.ctx.logger.warning("每日意图未生成，保留原始日程")
            self.engine.invalidate_schedule()
            self.store.mark_dirty()

    async def sync_frequency(self):
        async with self.frequency_lock:
            await self.coordination.frequency()

    async def stop_background(self, names=None):
        jobs = [
            self.background_jobs.pop(name)
            for name in list(names or self.background_jobs)
            if name in self.background_jobs
        ]
        jobs.extend(self.silence_jobs.values())
        for task in jobs:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        self.greeting_retries.clear()
        self.coordination.summaries.clear()
        self.coordination.frequency_retries.clear()

    def schedule_background(self, name, operation, *args):
        current = self.background_jobs.get(name)
        if current and not current.done():
            return

        async def run():
            try:
                await operation(*args)
            except Exception:
                self.ctx.logger.exception("作息后台任务 %s 失败", name)

        self.background_jobs[name] = asyncio.create_task(run(), name=f"mai-day-{name}")

    async def loop(self):
        await asyncio.sleep(3)
        while True:
            try:
                if self.config.enabled:
                    key = self.engine.calendar_date(self.engine.now()).isoformat()
                    if key not in self.store.data["plans"]:
                        await self.prepare_schedule()
                        if key not in self.store.data["plans"]:
                            continue
                    self.schedule_background("prepare", self.prepare_day)
                    state, previous = self.engine.transition()
                    if not self.story_task or self.story_task.done():
                        self.story_task = asyncio.create_task(self.backfill_stories(), name="mai-day-stories")
                    self.engine.prune_history(self.engine.now())
                    self.prune_send_grants()
                    if previous and state["sleeping"] != previous["sleeping"]:
                        await self.stop_background(("catchup", "greeting", "frequency"))
                    await self.coordination.catchup(state["sleeping"], previous, process=False)
                self.schedule_background("frequency", self.sync_frequency)
                if self.config.enabled:
                    if self.store.data.get("catchup_pending"):
                        self.schedule_background("catchup", self.coordination.catchup, False, None)
                    if previous and (state["sleeping"] != previous["sleeping"] or self.greeting_retries):
                        self.schedule_background("greeting", self.greet, state, previous)
                await self.flush_state()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.ctx.logger.exception("生活调度失败；保留现有状态，下轮重试")
            await asyncio.sleep(self.config.tick_seconds)

    def observation(self, platform, group_id):
        if self.engine:
            return self.engine.is_group_observed(platform, group_id)
        return bool(group_id) and any(
            target.platform == platform and target.group_id == group_id
            for target in self.config.passive_observation_groups
        )

    def stream_observation(self, stream_id):
        route = self.store.data["routes"].get(stream_id, {})
        key = (route.get("platform", ""), route.get("group_id", ""))
        return self.observation(*key) or key in self.observation_peers

    async def check_observation(self, platform, group):
        key = (platform, group)
        now = asyncio.get_running_loop().time()
        if not group or self.observation_checks.get(key, 0) > now:
            return
        self.observation_checks[key] = now + self.config.tick_seconds
        if len(self.observation_checks) > self.config.scope.max_tracked_streams:
            oldest = next(iter(self.observation_checks))
            self.observation_checks.pop(oldest, None)
            self.observation_peers.discard(oldest)
        answer = await optional_api(
            self.ctx, "zeyr.mai-insights.is_observation_group", platform=platform, group_id=group
        )
        if answer and answer.get("value"):
            self.observation_peers.add(key)
        else:
            self.observation_peers.discard(key)

    async def is_admin(self, platform, user_id):
        if not self.config.enabled:
            return False
        if any(target.platform == platform and target.user_id == user_id for target in self.config.admins):
            return True
        external = await optional_api(
            self.ctx, "zeyr.mai-circle.is_admin", platform=platform, user_id=user_id
        )
        return bool(external and external.get("value"))

    @HookHandler("chat.receive.after_process")
    async def observe_message(self, message=None, **kwargs):
        # Never abort incoming messages. Only a genuinely participating Bot can defer sleep.
        if not self.config.enabled or not message:
            return {"action": "continue"}
        if not await self.in_scope(message, **kwargs):
            return {"action": "continue"}
        platform, uid, group, stream = identity(message)
        if not stream:
            return {"action": "continue"}
        self.coordination.frequency_retries.pop(stream, None)
        now = self.engine.now()
        routes = self.store.data["routes"]
        route = routes.pop(stream, {})
        routes[stream] = route
        while len(routes) > self.config.scope.max_tracked_streams:
            routes.pop(next(iter(routes)))
        route.update(
            platform=platform,
            group_id=group,
            user_id=uid,
            message_id=str(message.get("message_id") or ""),
            seen_at=now.isoformat(),
        )
        self.state_dirty = True
        if group:
            await self.check_observation(platform, group)
        try:
            bot = await confirmed_api(self.ctx, "zeyr.mai-circle.is_bot", platform=platform, user_id=uid)
        except (RuntimeError, TimeoutError):
            # Keep receiving the message, but never count an unknown lookup as
            # confirmed human activity or use it to defer sleep.
            await self.try_silence(stream)
            return {"action": "continue"}
        if not message.get("is_bot") and not (bot and bot.get("value")):
            route["human_at"] = now.isoformat()
            self.coordination.participant(stream, uid, now)
            last = self.last_bot.get(stream)
            if (
                last
                and now - last <= timedelta(minutes=self.config.engaged_minutes)
                and not self.stream_observation(stream)
            ):
                if group or self.config.private_delay_sleep:
                    self.engine.defer_sleep(now, self.config.private_delay_multiplier if not group else 1)
        else:
            updated = dict(message)
            info = {**updated.get("message_info", {})}
            info["additional_config"] = {
                **(info.get("additional_config") or {}),
                "circle_is_bot": True,
                "circle_reply_weight": (info.get("additional_config") or {}).get("circle_reply_weight", 0.5),
            }
            updated["message_info"] = info
            return {"action": "continue", "modified_kwargs": {**kwargs, "message": updated}}
        if group:
            await self.try_silence(stream)
        return {"action": "continue"}

    async def flush_state(self):
        if self.state_dirty:
            self.store.mark_dirty()
            self.state_dirty = False
        await self.store.flush()

    async def try_silence(self, stream, *, wait=True):
        if not stream:
            return

        async def run():
            try:
                async with asyncio.timeout(0.5):
                    await self.coordination.silence_stream(stream)
            except Exception as exc:
                self.coordination.lease.failed(stream, type(exc).__name__)

        task = self.silence_jobs.get(stream)
        if task is None:
            if len(self.silence_jobs) >= self.config.scope.max_tracked_streams:
                return
            task = asyncio.create_task(run(), name="mai-day-silence")
            self.silence_jobs[stream] = task
            task.add_done_callback(lambda done: self.silence_jobs.pop(stream, None))
        await asyncio.wait({task}, timeout=0.5 if wait else 0)

    @staticmethod
    def hint_turn_id(kwargs):
        turn = kwargs.get("logical_turn_id") or kwargs.get("reply_message_id")
        if not turn:
            for item in reversed(kwargs.get("items", [])):
                if item.get("item_type") == "UserMessageItem":
                    meta = item.get("meta") or {}
                    turn = meta.get("logical_turn_id") or meta.get("item_id")
                    if turn:
                        break
        stream = kwargs.get("session_id") or kwargs.get("stream_id") or ""
        return f"{stream}:{turn}" if turn else ""

    @HookHandler("maisaka.planner.before_request", order=HookOrder.LATE)
    async def planner(self, **kwargs):
        if not await self.in_scope(**kwargs):
            return {"action": "continue"}
        if not self.config.enabled:
            return {"action": "continue"}
        state = self.engine.state()
        stream = str(kwargs.get("session_id") or kwargs.get("stream_id") or "")
        if (state["sleeping"] and self.config.sleep_silence) or self.stream_observation(stream):
            await self.try_silence(stream, wait=False)
            kwargs["tool_definitions"] = [
                tool
                for tool in kwargs.get("tool_definitions", [])
                if tool.get("function", {}).get("name")
                not in (
                    "reply",
                    "send_emoji",
                    "send_poke",
                    "react_emoji",
                    "open_private_chat",
                    "forward_messages",
                )
            ]
        return inject(
            kwargs,
            "mai-day",
            self.narrative_hint(state, self.hint_turn_id(kwargs), consume=False),
            min(200, self.config.hint_chars + (160 if self.recent_stories() else 0)),
        )

    @HookHandler("maisaka.replyer.before_request", order=HookOrder.LATE)
    async def replyer(self, **kwargs):
        if kwargs.get("request_type") == "plugin.replyer":
            return {"action": "continue"}
        if not await self.in_scope(**kwargs):
            return {"action": "continue"}
        if not self.config.enabled:
            return {"action": "continue"}
        state = self.engine.state()
        stream = str(kwargs.get("session_id") or kwargs.get("stream_id") or "")
        if self.stream_observation(stream) or (state["sleeping"] and self.config.sleep_silence):
            return {"action": "abort", "custom_result": {"reason": state["phase"]}}
        return inject(
            kwargs,
            "mai-day",
            self.narrative_hint(state, self.hint_turn_id(kwargs)),
            min(200, self.config.hint_chars + (160 if self.recent_stories() else 0)),
        )

    @staticmethod
    def text_key(text):
        return hashlib.sha256(text.encode()).hexdigest()

    def prune_send_grants(self):
        now = self.engine.now()
        self.send_grants = {
            key: grant
            for key, grant in self.send_grants.items()
            if parse(grant["expires_at"]) > now
            and (grant.get("purpose") != "share" or grant["id"] in self.store.data["leases"])
        }

    @HookHandler("send_service.before_send", order=HookOrder.LATE)
    async def before_send(self, message=None, **kwargs):
        if not self.config.enabled or not message:
            return {"action": "continue"}
        platform, _, group, stream = identity(message)
        if self.observation(platform, group) or self.stream_observation(stream):
            return {"action": "abort", "custom_result": {"reason": "observation_only"}}
        if not await self.in_scope(stream_id=stream):
            return {"action": "continue"}
        text = str(message.get("processed_plain_text") or "")
        output = (message.get("message_info") or {}).get("additional_config") or {}
        if output.get("service_output"):
            grant = self.service_grants.get((stream, str(output.get("service_grant_id") or "")))
            if (
                output.get("source_plugin") in SERVICE_OUTPUT_PLUGINS
                and grant
                and grant["expires_at"] > self.engine.now()
                and grant["image_sha256"] == str(output.get("service_image_sha256") or "")
                and (grant["purpose"] == "image" or grant["text"] == text)
            ):
                self.service_grants.pop((stream, str(output["service_grant_id"])), None)
                message.setdefault("message_info", {}).setdefault("additional_config", {})[
                    "service_purpose"
                ] = grant["purpose"]
                return {"action": "continue", "modified_kwargs": {**kwargs, "message": message}}
        grant = self.send_grants.get((stream, self.text_key(text)))
        granted = grant and parse(grant["expires_at"]) > self.engine.now()
        if granted:
            if grant.get("purpose") == "share" and not self.engine.free(stream, ignore_lease=True)[0]:
                return {"action": "abort", "custom_result": {"reason": "share_window_closed"}}
            info = message.setdefault("message_info", {})
            info.setdefault("additional_config", {})["zeyr_day_lease"] = grant["id"]
            return {"action": "continue", "modified_kwargs": {**kwargs, "message": message}}
        if self.config.sleep_silence and self.engine.state()["sleeping"]:
            return {"action": "abort", "custom_result": {"reason": "sleep"}}
        return {"action": "continue"}

    @HookHandler("send_service.after_send")
    async def after_send(self, message=None, sent=False, **kwargs):
        if self.config.enabled and sent and message:
            if ((message.get("message_info") or {}).get("additional_config") or {}).get("service_output"):
                return {"action": "continue"}
            _, _, _, stream = identity(message)
            self.last_bot[stream] = self.engine.now()
        return {"action": "continue"}

    async def greet(self, state, previous):
        # Catch sleep transitions within the greeting window, never replay old transitions after restart.
        if str(state.get("current_block", {}).get("id", "")).endswith(":nap") or str(
            previous.get("block_id", "")
        ).endswith(":nap"):
            self.greeting_retries.clear()
            return
        changed = state["sleeping"] != previous["sleeping"]
        kind = "晚安" if state["sleeping"] else "早安"
        mode = self.config.good_night_mode if state["sleeping"] else self.config.good_morning_mode
        if mode != "proactive":
            self.greeting_retries.clear()
            return
        now = self.engine.now()
        if changed:
            self.greeting_retries.clear()
        for stream in self.greeting_retries.keys() - self.store.data["routes"].keys():
            del self.greeting_retries[stream]

        async def greet_route(stream, route):
            retry = self.greeting_retries.get(stream)
            if not retry and not changed:
                return
            if retry and parse(retry["expires_at"]) <= now:
                del self.greeting_retries[stream]
                return
            if retry and parse(retry["retry_at"]) > now:
                return
            retry = self.greeting_retries.pop(stream, None) or {
                "key": f"{state['calendar_date']}:{kind}:{stream}",
                "expires_at": (now + timedelta(minutes=self.config.greeting_window_minutes)).isoformat(),
            }
            key = retry["key"]
            if key in self.store.data["greetings"] or self.engine.now() >= parse(retry["expires_at"]):
                return
            matches = any(
                target.platform == route.get("platform")
                and (
                    (target.group_id and target.group_id == route.get("group_id"))
                    or (
                        not target.group_id
                        and not route.get("group_id")
                        and target.user_id == route.get("user_id")
                    )
                )
                for target in self.config.targets
            )
            if not matches or self.stream_observation(stream):
                return
            try:
                if not route.get("human_at") or self.engine.now() - parse(route["human_at"]) > timedelta(
                    minutes=self.config.active_group_recent_minutes
                ):
                    return
                if not await self.target_in_scope(
                    route.get("platform", "qq"), route.get("group_id", ""), route.get("user_id", ""), stream
                ):
                    return
                async with asyncio.timeout(75):
                    await self.send_greeting(stream, kind, state, key, retry)
                if key in self.store.data["greetings"]:
                    return
                reason = "未确认发送成功"
            except Exception as exc:
                reason = type(exc).__name__
            if key in self.store.data["greetings"] or stream not in self.store.data["routes"]:
                return
            if backoff(retry, self.engine.now()) and parse(retry["retry_at"]) < parse(retry["expires_at"]):
                self.greeting_retries[stream] = retry
            self.ctx.logger.warning(
                "会话 %s 问候失败（%s，第 %d 次）", stream, reason, retry.get("attempts", 1)
            )

        await run_routes(self.store.data["routes"], greet_route)

    async def send_greeting(self, stream, kind, state, key, retry=None):
        # Use a separate Replyer writing request, then send the exact generated text with a short-lived grant.
        # This avoids treating proactive.trigger's queued=True as a delivery receipt.
        lease = self.engine.reserve(stream, purpose=f"greeting:{kind}")["lease"]
        sent, receipt = False, ""
        grant_key = None
        try:
            text = (retry or {}).get("text", "")
            if not text:
                context = self.store.data["plans"].get(state["calendar_date"], {})
                holidays = [entry["title"] for entry in context.get("calendar", {}).get("events_today", [])]
                routine = [entry["value"] for entry in context.get("routine", []) if entry.get("value")]
                reference = "。".join(
                    filter(None, (state["anchor"], "、".join(holidays), "。".join(routine)))
                )
                response = await self.ctx.maisaka.reply.generate(
                    stream,
                    reference=reference,
                    format_instruction=render(self.config.greeting_instruction, kind=kind),
                    timeout_ms=60000,
                )
                if not isinstance(response, dict) or not response.get("success"):
                    return
                text = str(response.get("text") or "").strip()
                if not text:
                    return
                if retry is not None:
                    retry["text"] = text
            current = self.engine.state()
            if (
                not self.config.enabled
                or current["sleeping"] != state["sleeping"]
                or parse(lease["expires_at"]) <= self.engine.now()
                or (retry and parse(retry["expires_at"]) <= self.engine.now())
                or (retry and stream not in self.store.data["routes"])
                or self.stream_observation(stream)
            ):
                return
            grant_key = (stream, self.text_key(text))
            self.send_grants[grant_key] = lease
            response = await self.ctx.send.text(
                text, stream, return_details=True, sync_to_maisaka_history=True
            )
            sent = send_succeeded(response)
            receipt = send_receipt(response, lease["id"]) if sent else ""
            if sent:
                self.store.data["greetings"][key] = receipt
        finally:
            if grant_key:
                self.send_grants.pop(grant_key, None)
            self.engine.settle(lease["id"], sent, receipt)

    @Tool(
        "query_today_schedule",
        description="查询今日作息、当前状态与空闲时段，或记录临时日程变化。",
        parameters=[
            ToolParameterInfo(
                name="scope", description="plan / current / events / all", required=False, default="all"
            ),
            ToolParameterInfo(name="start", description="查档期开始 ISO 时间", required=False, default=""),
            ToolParameterInfo(name="end", description="查档期结束 ISO 时间", required=False, default=""),
            ToolParameterInfo(
                name="event_text", description="记录刚发生的生活变化", required=False, default=""
            ),
        ],
        visibility="visible",
    )
    async def query_schedule(self, scope="all", start="", end="", event_text="", **kwargs):
        if not self.config.enabled:
            return result(error="作息插件已停用")
        if not await self.in_scope(**kwargs):
            return result(error="当前会话不在插件生效范围")
        if scope not in ("all", "plan", "current", "events"):
            return result(error="scope 应为 all / plan / current / events")
        now = self.engine.now()
        if start:
            try:
                return await self.api_availability(start, end)
            except ValueError as exc:
                return result(error=str(exc))
        if event_text:
            chat = ChatIdentity.from_message(kwargs.get("message") or kwargs, kwargs.get("stream_id") or "")
            route = self.store.data["routes"].get(chat.stream_id, {})
            message_id = route.get("message_id", "")
            if not chat.user_id or chat.user_id != route.get("user_id") or not message_id:
                return result(error="记录动态需要真实当前消息")
            return result(
                self.engine.event(
                    "self_note",
                    event_text[:1000],
                    now,
                    event_id=f"note:{chat.stream_id}:{message_id}",
                    stream_id=chat.stream_id,
                )
            )
        data = {"recent_stories": self.recent_stories()}
        if scope in ("all", "plan"):
            today = self.engine.calendar_date(now)
            data["plan"] = self.store.data["plans"].get(today.isoformat()) or self.engine.draft(today)
        if scope in ("all", "current"):
            data["state"] = self.engine.state(now)
            data["effective_blocks"] = self.engine.effective_blocks(now)
        if scope in ("all", "events"):
            cutoff = now - timedelta(days=self.config.window_days)
            stream = str(kwargs.get("stream_id") or kwargs.get("session_id") or "")
            data["events"] = [
                row
                for row in self.store.data["events"]
                if parse(row["at"]) >= cutoff
                and (
                    stream
                    and row.get("stream_id") == stream
                    or row["kind"] in ("wake", "sleep", "sleep_compensated")
                )
            ]
        return result(self.sanitize_projection(data))

    @classmethod
    def sanitize_projection(cls, value):
        if isinstance(value, list):
            return [cls.sanitize_projection(item) for item in value]
        if not isinstance(value, dict):
            return value
        if str(value.get("id", "")).startswith("todo:") and "start" in value:
            return {
                "start": value["start"],
                "end": value["end"],
                "title": "有安排",
                "flexibility": value["flexibility"],
            }
        if "current_block" in value and str((value.get("current_block") or {}).get("id", "")).startswith(
            "todo:"
        ):
            value = {**value, "title": "有安排"}
        return {
            key: cls.sanitize_projection(item)
            for key, item in value.items()
            if key not in ("frequency_adjust", "calendar", "anchor")
        }

    @API("authorize_service_send", public=True, version="1")
    async def api_service_send(
        self, stream_id: str, text: str = "", kind: str = "text", image_sha256: str = "", **kwargs
    ):
        # Code-only API, never exposed as a model Tool. Authorization expires after 30 seconds.
        is_image = kind == "image"
        if kind not in ("text", "image") or (not is_image and image_sha256):
            return result(error="服务消息类型或摘要无效")
        if is_image and (
            not isinstance(image_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", image_sha256)
        ):
            return result(error="图片服务授权需要内容的 SHA-256 摘要")
        if not stream_id or (not is_image and (not text.strip() or len(text) > 10000)):
            return result(error="需要会话和 1–10000 字的服务消息")
        now = self.engine.now()
        self.service_grants = {
            key: grant for key, grant in self.service_grants.items() if grant["expires_at"] > now
        }
        grant_id = uuid.uuid4().hex
        self.service_grants[(stream_id, grant_id)] = {
            "expires_at": now + timedelta(seconds=self.config.service_grant_seconds),
            "purpose": "image" if is_image else "text",
            "text": text,
            "image_sha256": image_sha256,
        }
        return result({"value": True, "grant_id": grant_id})

    @API("revoke_service_send", public=True, version="1")
    async def api_revoke_service_send(
        self, stream_id: str, text: str = "", kind: str = "text", grant_id: str = "", **kwargs
    ):
        grant_id = str(grant_id or kwargs.get("grant_id") or "")
        if grant_id:
            self.service_grants.pop((stream_id, grant_id), None)
        return result({"value": True})

    @API("check_availability", public=True, version="1")
    async def api_availability(self, start, end="", calendar_contexts=None, **kwargs):
        if not self.config.enabled:
            if calendar_contexts is not None:
                return result({"availability": "disabled"})
            return result(error="作息插件已停用")
        try:
            now = self.engine.now()
            left, right = self.engine.availability_window(start, end, now)
            if calendar_contexts is None and left < now:
                raise ValueError("查档期请选择尚未开始的时间")
            day = left.astimezone(self.engine.zone).date()
            first = day - timedelta(days=1)
            count = (right.astimezone(self.engine.zone).date() - first).days + 1
            dates = [(first + timedelta(days=offset)).isoformat() for offset in range(count)]
            if calendar_contexts is None:
                todos, *contexts_list = await asyncio.gather(
                    optional_api(
                        self.ctx,
                        "zeyr.mai-calendar.get_schedulable_todos",
                        date=first.isoformat(),
                        days=count,
                    ),
                    *(
                        optional_api(self.ctx, "zeyr.mai-calendar.get_day_context", date=stamp)
                        for stamp in dates
                    ),
                )
                contexts = {stamp: context or {} for stamp, context in zip(dates, contexts_list)}
            else:
                if not isinstance(calendar_contexts, dict) or not all(
                    isinstance(context, dict) for context in calendar_contexts.values()
                ):
                    raise ValueError("日历上下文格式无效")
                contexts = calendar_contexts
                todos = {"items": []}
            items = [
                {
                    **row,
                    "id": f"todo:{row['id']}",
                    "title": "有安排",
                    "sleeping": False,
                    "flexibility": "locked"
                    if row.get("ownership") == "mutual"
                    else row.get("flexibility", "soft"),
                    "negotiable": row.get("ownership") != "mutual" and row.get("flexibility") != "locked",
                }
                for row in (todos or {}).get("items", [])
            ]
            answer = self.engine.availability(
                start, end, contexts, items if todos is not None else None, now=now
            )
            return result(self.sanitize_projection(answer))
        except ValueError as exc:
            return result(error=str(exc))

    async def get_config_widget_state(self):
        states = await super().get_config_widget_state()
        if not self.config.enabled:
            return {
                **states,
                "wake_now": ConfigWidgetState(disabled=True),
                "render_timeline": ConfigWidgetState(disabled=True),
                "regenerate_plan": ConfigWidgetState(disabled=True),
                "catchup_status": ConfigWidgetState(text="生活状态尚未启用。"),
            }
        catchup_rows = [
            f"会话 {stream[:12]}：读过 {info.get('messages_read', 0)} 条消息{'（已按上限截断更早内容）' if info.get('truncated') else ''}"
            for stream, info in self.coordination.status.items()
        ]
        freq_rows = [
            f"群会话 {stream[:12]}：当前倍率 ×{value[1]:.2f}"
            for stream, value in self.coordination.owned.items()
        ]
        catchup_text = "、".join(catchup_rows) if catchup_rows else "今天醒来还没有超过门槛需要爬楼的群"
        errors = self.coordination.lease.errors
        freq_text = "、".join(freq_rows) if freq_rows else "暂未向群聊下发频率倍率（待消息触发后更新）"
        if errors:
            freq_text += "；频率控制失败：" + "、".join(
                f"{key[:12]}：{value}" for key, value in errors.items()
            )
        return {
            **states,
            "wake_now": ConfigWidgetState(disabled=not bool(self.engine)),
            "render_timeline": ConfigWidgetState(
                disabled=not self.engine or bool(self.widget_task and not self.widget_task.done())
            ),
            "regenerate_plan": ConfigWidgetState(disabled=not self.engine),
            "catchup_status": ConfigWidgetState(
                image=self.timeline_image,
                text=f"醒来爬楼：{catchup_text}\n群聊频率：{freq_text}\n睡眠时仍会触发一次规划调用；第三方插件的直接戳人与贴表情不在本插件范围内。"[
                    :2000
                ],
            ),
        }

    async def render_timeline(self):
        try:
            rows = self.engine.effective_blocks(self.engine.now())
            body = "".join(
                f"<tr><td>{html.escape(row['start'][11:16])}–{html.escape(row['end'][11:16])}</td><td>{html.escape(row['title'])}</td><td>{html.escape(row['flexibility'])}</td></tr>"
                for row in rows
                if parse(row["end"]) > self.engine.now()
            )
            image = await self.ctx.render.html2png(
                "<html><meta charset='utf-8'><body style='font:18px sans-serif;padding:24px;background:#f4f5f7'><h2>今日后续时间线</h2><table cellspacing='12'>"
                + body
                + "</table></body></html>",
                allow_network=False,
            )
            if isinstance(image, dict) and image.get("image_base64"):
                self.timeline_image = "data:image/png;base64," + image["image_base64"]
        except Exception:
            self.ctx.logger.warning("时间线渲染失败，继续提供文字状态")

    async def on_config_widget_action(self, action_id):
        if not self.config.enabled and action_id in ("wake_now", "render_timeline", "regenerate_plan"):
            raise ValueError(self.setup_hint)
        if action_id == "render_timeline" and self.engine:
            if not self.widget_task or self.widget_task.done():
                self.widget_task = asyncio.create_task(self.render_timeline())
            return
        if action_id == "regenerate_plan" and self.engine:
            now = self.engine.now()
            day = self.engine.calendar_date(now)
            self.engine.replan_future(day, now)
            return
        if action_id == "wake_now" and self.engine:
            await self.wake_temporarily()
            return
        await super().on_config_widget_action(action_id)

    @API("get_state", public=True, version="1")
    async def api_state(self, stream_id="", **kwargs):
        state = self.engine.state()
        if str((state.get("current_block") or {}).get("id", "")).startswith("todo:"):
            state["current_block"] = self.sanitize_projection(state["current_block"])
            state["anchor"] = render(self.config.anchor_template, title="有安排", status="")
        route = self.store.data["routes"].get(stream_id, {})
        group = route.get("group_id")
        owned_scope = not stream_id or (group and await self.in_scope(stream_id=stream_id))
        is_obs = bool(group and self.stream_observation(stream_id))
        sleeping_silent = bool(state["sleeping"] and self.config.sleep_silence)
        return result(
            {
                **state,
                "frequency_owner": bool(
                    stream_id in self.coordination.owned
                    or (
                        self.config.enabled
                        and (is_obs or (owned_scope and (self.config.weights.enabled or sleeping_silent)))
                    )
                ),
            }
        )

    @API("is_free_for_sharing", public=True, version="1")
    async def api_free(self, stream_id="", group_id="", **kwargs):
        if not await self.in_scope(stream_id=stream_id or group_id):
            return result({"value": False, "reason": "outside_scope"})
        if self.stream_observation(stream_id or group_id):
            return result({"value": False, "reason": "observation_only"})
        if not self.target_active(stream_id or group_id):
            return result({"value": False, "reason": "inactive_target"})
        allowed, reason = self.engine.free(stream_id or group_id)
        return result({"value": allowed, "reason": reason})

    @API("append_dynamic_event", public=True, version="1")
    async def api_event(self, text: str, source: str, event_id: str, **kwargs):
        if not event_id or not text.strip() or len(text) > 4000:
            return result(error="需要 event_id 与 1–4000 字的 text")
        event = self.engine.event("external", text, self.engine.now(), source=source, event_id=event_id)
        await self.store.flush()
        return result(event)

    def target_active(self, stream):
        route = self.store.data["routes"].get(stream, {})
        return bool(
            route.get("human_at")
            and self.engine.now() - parse(route["human_at"])
            <= timedelta(minutes=self.config.active_group_recent_minutes)
        )

    @API("reserve_share", public=True, version="1")
    async def api_reserve(self, stream_id: str, **kwargs):
        if self.stream_observation(stream_id):
            return result({"value": False, "reason": "observation_only"})
        if not self.target_active(stream_id):
            return result({"value": False, "reason": "inactive_target"})
        if not await self.in_scope(stream_id=stream_id):
            return result({"value": False, "reason": "outside_scope"})
        return result(self.engine.reserve(stream_id))

    @API("authorize_share", public=True, version="1")
    async def api_authorize(self, lease_id: str, text: str, **kwargs):
        lease = self.store.data["leases"].get(lease_id)
        if not lease or parse(lease["expires_at"]) <= self.engine.now():
            return result(error="发送租约不存在或已过期")
        if not text.strip() or len(text) > 10000:
            return result(error="发送内容需要 1–10000 字")
        if self.stream_observation(lease["stream_id"]) or not await self.in_scope(
            stream_id=lease["stream_id"]
        ):
            return result({"value": False, "reason": "outside_scope"})
        if lease_id not in self.store.data["leases"] or parse(lease["expires_at"]) <= self.engine.now():
            return result(error="发送租约不存在或已过期")
        allowed, reason = self.engine.free(lease["stream_id"], ignore_lease=True)
        if not allowed:
            return result({"value": False, "reason": reason})
        self.send_grants[(lease["stream_id"], self.text_key(text))] = lease
        return result({"value": True, "expires_at": lease["expires_at"]})

    @API("settle_share", public=True, version="1")
    async def api_settle(self, lease_id: str, sent: bool, receipt_id: str = "", **kwargs):
        try:
            settlement = self.engine.settle(lease_id, sent, receipt_id)
            self.prune_send_grants()
            return result(settlement)
        except ValueError as exc:
            return result(error=str(exc))

    @Command(
        "schedule_add",
        pattern=r"^/日程\s*\+\s*(?P<start>\d{2}:\d{2})(?:-(?P<end>\d{2}:\d{2}))?\s+(?P<title>.+?)(?:\s+\[(?P<flex>locked|soft|open)\])?$",
    )
    async def schedule_add(self, message=None, matched_groups=None, stream_id="", **kwargs):
        if not self.config.enabled:
            return False, "作息插件已停用", 1
        if not await self.in_scope(message, stream_id=stream_id):
            return False, "当前会话不在插件生效范围", 1
        platform, uid, _, _ = identity(message or {})
        if not await self.is_admin(platform, uid):
            return False, "需要管理员权限", 1
        groups = matched_groups or {}
        try:
            end = groups.get("end")
            if not end:
                start = self.engine.wall(self.engine.calendar_date(self.engine.now()), groups["start"])
                end = (start + timedelta(hours=1)).strftime("%H:%M")
            block = Block(
                start=groups["start"],
                end=end,
                title=groups["title"],
                flexibility=groups.get("flex") or "soft",
            )
            self.engine.add_manual(block, self.engine.now())
            await self.command_response("日程已添加", stream_id)
            return True, "日程已添加", 2
        except (ValueError, KeyError) as exc:
            await self.command_response(str(exc), stream_id)
            return False, str(exc), 1

    async def command_response(self, text, stream):
        # Exact output grant for this validated command; never a stream-wide bypass.
        expiry = self.engine.now() + timedelta(seconds=self.config.service_grant_seconds)
        key = (stream, self.text_key(text))
        self.send_grants[key] = {"id": "command", "expires_at": expiry.isoformat()}
        try:
            await self.ctx.send.text(text, stream)
        finally:
            self.send_grants.pop(key, None)

    @Command("wake", pattern=r"^/唤醒$")
    async def wake(self, message=None, stream_id="", **kwargs):
        if not self.config.enabled:
            return False, "作息插件已停用", 1
        if not await self.in_scope(message, stream_id=stream_id):
            return False, "当前会话不在插件生效范围", 1
        platform, uid, _, _ = identity(message or {})
        if not await self.is_admin(platform, uid):
            return False, "需要管理员权限", 1
        await self.wake_temporarily()
        await self.command_response("临时唤醒已生效", stream_id)
        return True, "临时唤醒已生效", 2

    async def wake_temporarily(self, minutes=None):
        now = self.engine.now()
        duration = self.config.wake_minutes if minutes is None else max(5, min(240, int(minutes)))
        until = now + timedelta(minutes=duration)
        self.store.data["wake_until"] = until.isoformat()
        self.engine.event("admin_wake", f"保持清醒到 {until.strftime('%H:%M')}", now)
        await self.sync_frequency()
        await self.store.commit()
        return until.isoformat()

    @staticmethod
    def _serialize_week(week: Week) -> dict:
        return {
            "weekdays": [block.model_dump() for block in week.weekdays],
            "weekend": [block.model_dump() for block in week.weekend],
            "overrides": {
                str(override.weekday): [block.model_dump() for block in override.blocks]
                for override in week.overrides
            },
        }

    def _schedule_meta(self) -> dict:
        defaults = {p.name: p for p in presets()}
        merged = {**defaults, **self.config.preset_map}
        overrides = self.engine.runtime_overrides() if self.engine else {}
        effective_preset = self.engine.active_preset() if self.engine else self.config.preset
        week = self.engine.active_week() if self.engine else merged[effective_preset]
        obs_overrides = overrides.get("observation_overrides")
        return {
            "effective_preset": effective_preset,
            "available_presets": {name: self._serialize_week(w) for name, w in merged.items()},
            "week_template": self._serialize_week(week),
            "daily_polish_enabled": self.daily_polish_enabled(),
            "story_backfill_enabled": self.story_backfill_enabled(),
            "has_custom_template": bool(isinstance(overrides.get("week_template"), dict)),
            "scope_overrides": self.effective_scope_overrides(),
            "observation_overrides": dict(obs_overrides) if isinstance(obs_overrides, dict) else {},
        }

    @API("panel_snapshot", public=False, version="1")
    async def api_panel_snapshot(self, date: str = "", **kwargs):
        meta = self._schedule_meta() if self.engine and self.store else {}
        if not self.config.enabled:
            return result(
                {
                    "enabled": False,
                    "ready": bool(self.engine),
                    "setup_hint": self.setup_hint,
                    "scope_summary": self.config.scope.model_dump(),
                    "observation_groups": self.effective_observation_groups(),
                    **meta,
                }
            )
        if not self.engine or not self.store:
            return result({"enabled": bool(self.config.enabled), "ready": False})
        now = self.engine.now()
        today = self.engine.calendar_date(now)
        state = self.engine.state(now)
        blocks = [
            row
            for row in self.engine.effective_blocks(now)
            if row["start"][:10] == today.isoformat() or row["end"][:10] == today.isoformat()
        ]
        events = list(self.store.data.get("events", []))[-30:]
        catchup = [
            {
                "stream_id": stream,
                "messages_read": int(info.get("messages_read", 0)),
                "truncated": bool(info.get("truncated")),
            }
            for stream, info in self.coordination.status.items()
        ]
        frequency = [
            {"stream_id": stream, "original": float(val[0]), "current": float(val[1])}
            for stream, val in self.coordination.owned.items()
        ]
        share_allowed = (
            bool(self.config.enabled)
            and not state["sleeping"]
            and state["current_block"]["flexibility"] == "open"
        )
        share_reason = (
            "disabled"
            if not self.config.enabled
            else "sleeping"
            if state["sleeping"]
            else "open"
            if state["current_block"]["flexibility"] == "open"
            else "busy"
        )
        return result(
            {
                "ready": True,
                "enabled": bool(self.config.enabled),
                "preset": meta["effective_preset"],
                "config_preset": self.config.preset,
                "volatility_level": self.config.volatility_level,
                "timezone": self.config.timezone,
                "now": now.isoformat(),
                "calendar_date": today.isoformat(),
                "state": state,
                "effective_blocks": blocks,
                "block_stories": self.store.data.get("block_stories", {}),
                "story_jobs": {k: True for k, t in self.story_jobs.items() if not t.done()},
                "story_job_errors": dict(self.story_job_errors),
                "day_kind": self.day_kind(
                    today, (self.store.data["plans"].get(today.isoformat()) or {}).get("calendar", {})
                ),
                "scope_summary": self.config.scope.model_dump(),
                "observation_groups": self.effective_observation_groups(),
                "events": events,
                "catchup": catchup,
                "frequency": frequency,
                "frequency_errors": dict(self.coordination.lease.errors),
                "share_window": {"allowed": share_allowed, "reason": share_reason},
                "wake_until": str(self.store.data.get("wake_until") or ""),
                "sleep_debt_minutes": int(round(self.store.data.get("sleep_debt_minutes", 0))),
                **meta,
            }
        )

    @API("panel_action", public=False, version="1")
    async def api_panel_action(self, action: str, payload: dict | None = None, **kwargs):
        if not self.engine or not self.store:
            return result(error="作息引擎尚未就绪")
        data = dict(payload or {})
        now = self.engine.now()
        try:
            if action == "set_group_scope":
                platform = str(data.get("platform") or "qq").strip() or "qq"
                group_id = str(data.get("group_id") or "").strip()
                rule = str(data.get("rule") or "inherit").strip()
                overrides = self.set_group_scope_override(platform, group_id, rule)
                runtime_overrides = self.store.data.setdefault("runtime_overrides", {})
                if "observation" in data:
                    obs_map = runtime_overrides.setdefault("observation_overrides", {})
                    key = f"{platform}:{group_id}"
                    if data["observation"] is None:
                        obs_map.pop(key, None)
                    else:
                        obs_map[key] = bool(data["observation"])
                self.store.mark_dirty()
                await self.store.commit()
                await self.sync_frequency()
                return result({"scope_overrides": overrides})
            if action == "save_schedule":
                runtime_overrides = dict(self.engine.runtime_overrides())
                if data.get("reset_template"):
                    runtime_overrides.pop("week_template", None)
                    runtime_overrides.pop("preset", None)
                if "preset" in data and data["preset"] is not None:
                    preset = str(data["preset"]).strip()
                    valid_presets = {p.name for p in presets()} | set(self.config.preset_map)
                    if preset not in valid_presets:
                        raise ValueError("未知作息预设")
                    runtime_overrides["preset"] = preset
                    if "week_template" not in data and not data.get("keep_custom_template"):
                        runtime_overrides.pop("week_template", None)
                if "week_template" in data and data["week_template"] is not None:
                    validated = Week.model_validate(data["week_template"])
                    if not validated.weekdays and not validated.weekend:
                        raise ValueError("工作日和周末不能同时为空")
                    runtime_overrides["week_template"] = self._serialize_week(validated)
                if "daily_polish_enabled" in data and data["daily_polish_enabled"] is not None:
                    runtime_overrides["daily_polish_enabled"] = bool(data["daily_polish_enabled"])
                if "story_backfill_enabled" in data and data["story_backfill_enabled"] is not None:
                    runtime_overrides["story_backfill_enabled"] = bool(data["story_backfill_enabled"])
                self.store.data["runtime_overrides"] = runtime_overrides
                self.engine.invalidate_schedule()
                self.store.mark_dirty()
                if data.get("replan_today") and self.config.enabled:
                    today = self.engine.calendar_date(now)
                    self.engine.replan_future(today, now)
                await self.store.commit()
                return result({"saved": True, "effective_preset": self.engine.active_preset()})
            if not self.config.enabled:
                return result(error=self.setup_hint)
            if action in ("save_story", "generate_story"):
                block_id = str(data.get("block_id") or "")
                block = next(
                    (row for row in self.engine.effective_blocks(now) if row["id"] == block_id), None
                )
                if not block:
                    block = next(
                        (
                            event["block"]
                            for event in reversed(self.store.data["events"])
                            if event.get("block", {}).get("id") == block_id
                        ),
                        None,
                    )
                if not block:
                    raise ValueError("找不到该时段")
                if action == "generate_story":
                    if self.store.data.get("block_stories", {}).get(block_id, {}).get("locked_by_user"):
                        raise ValueError("该故事已由你编辑锁定，请直接编辑保存")
                    if block.get("sleeping") or parse(block["end"]) > now:
                        raise ValueError("仅能补写已结束的非睡眠时段")
                    running = block_id in self.story_jobs and not self.story_jobs[block_id].done()
                    if not running:
                        self.story_job_errors.pop(block_id, None)
                        self.story_jobs[block_id] = asyncio.create_task(self._run_story_job(block))
                    return result({"started": not running, "running": True, "block_id": block_id})
                summary = str(data.get("summary") or "").strip()
                if not 1 <= len(summary) <= 80:
                    raise ValueError("故事须为1至80字")
                if block.get("sleeping") or parse(block["start"]) > now:
                    raise ValueError("只能编辑已开始的非睡眠时段")
                story = {
                    "block_id": block_id,
                    "start": block["start"],
                    "end": block["end"],
                    "summary": summary,
                    "mood": str(data.get("mood") or "")[:30],
                    "locked_by_user": True,
                }
                self.store.data.setdefault("block_stories", {})[block_id] = story
                await self.store.commit()
                return result({"story": story})
            if action == "wake_now":
                minutes = data.get("minutes")
                until = await self.wake_temporarily(minutes=minutes)
                return result({"wake_until": until})
            if action == "replan_future":
                today = self.engine.calendar_date(now)
                future = self.engine.replan_future(today, now)
                await self.store.commit()
                return result({"rearranged": len(future)})
            if action == "add_manual":
                title = str(data.get("title") or "").strip()[:80]
                if not title:
                    raise ValueError("活动名称不能为空")
                day_raw = str(data.get("day") or "").strip()
                target_day = date.fromisoformat(day_raw) if day_raw else self.engine.calendar_date(now)
                flex = str(data.get("flexibility") or "locked")
                if flex not in ("locked", "soft", "open"):
                    raise ValueError("日程类型应为 locked / soft / open")
                block = Block(
                    start=str(data.get("start") or ""),
                    end=str(data.get("end") or ""),
                    title=title,
                    flexibility=flex,
                )
                row = self.engine.add_manual(block, now, day=target_day)
                await self.store.commit()
                return result({"block": row})
            if action == "add_note":
                text = str(data.get("text") or "").strip()[:300]
                if not text:
                    raise ValueError("动态内容不能为空")
                row = self.engine.event("self_note", text, now, source="panel")
                await self.store.commit()
                return result({"event": row})
            return result(error=f"未知操作: {action}")
        except (TypeError, ValueError, KeyError) as exc:
            return result(error=str(exc))

    @staticmethod
    def day_kind(day, context):
        if context.get("day_kind"):
            return context["day_kind"]
        if context.get("is_workday") is True:
            return "调休补班" if day.weekday() >= 5 else "普通工作日"
        if context.get("is_workday") is False:
            return "法定假日" if context.get("events_today") or day.weekday() < 5 else "普通周末"
        return "普通周末" if day.weekday() >= 5 else "普通工作日"


def create_plugin():
    return Plugin()
