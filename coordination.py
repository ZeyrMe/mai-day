"""Background catch-up and reversible single-writer frequency coordination."""

import asyncio
import contextlib
import json
import time
from datetime import timedelta

from .engine import parse
from .frequency_lease import FrequencyLease, yield_peer
from .runtime import confirmed_api, identity, optional_api, render

MAX_ATTEMPTS = 4


async def run_routes(routes, operation, limit=4):
    pending = iter(list(routes.items()))

    async def worker():
        for stream, route in pending:
            await operation(stream, route)

    async with asyncio.TaskGroup() as tasks:
        for _ in range(min(limit, len(routes))):
            tasks.create_task(worker())


def backoff(record, now):
    attempts = record.get("attempts", 0) + 1
    record.update(
        attempts=attempts,
        at=now.isoformat(),
        retry_at=(now + timedelta(minutes=2 ** (attempts - 1))).isoformat(),
    )
    return attempts < MAX_ATTEMPTS


class Coordination:
    def __init__(self, plugin):
        self.plugin = plugin
        self.lease = FrequencyLease()
        self.users = {}
        self.status = {}
        self.means = {}
        self.summaries = {}
        self.frequency_retries = {}

    def participant(self, stream, user, now):
        config = self.plugin.config.weights
        users = self.users.setdefault(stream, {})
        users[user] = now
        cutoff = now - timedelta(minutes=config.participant_window_minutes)
        self.users[stream] = {uid: at for uid, at in users.items() if at > cutoff}
        limit = self.plugin.config.scope.max_tracked_streams
        while len(self.users) > limit:
            del self.users[next(iter(self.users))]

    @property
    def owned(self):
        return self.lease.owned

    async def take_frequency(self, stream):
        ctx = self.plugin.ctx
        return await yield_peer(ctx, "mai-insights", stream) and await yield_peer(ctx, "mai-circle", stream)

    async def _route_in_scope(self, stream, route):
        return await self.plugin.target_in_scope(
            route.get("platform", "qq"), route.get("group_id", ""), route.get("user_id", ""), stream
        )

    def _sleep_silent(self):
        return self.plugin.config.sleep_silence and self.plugin.engine.state()["sleeping"]

    async def _apply_adjust(self, stream, desired, *, revision=None):
        p = self.plugin
        if not p.config.enabled or not p.store.data["routes"].get(stream, {}).get("group_id"):
            return False
        if await self.lease.apply(p.ctx, stream, desired, handoff=self.take_frequency, revision=revision):
            self.frequency_retries.pop(stream, None)
            recorded = p.store.data.setdefault("frequency_adjust", {})
            if recorded.get(stream) != desired:
                recorded[stream] = desired
                p.store.mark_dirty()
            return True
        return False

    async def sync_adjust(self, stream, desired, revision, state):
        retry = self.frequency_retries.get(stream)
        if stream in self.owned or stream in self.lease.pending:
            self.frequency_retries.pop(stream, None)
            retry = None
        elif retry and retry["state"] == state and time.monotonic() < retry["retry_at"]:
            return
        if await self._apply_adjust(stream, desired, revision=revision):
            return
        if (
            revision.is_set()
            or stream in self.owned
            or stream in self.lease.pending
            or stream not in self.lease.errors
        ):
            return
        delay = min(900, retry["delay"] * 2) if retry and retry["state"] == state else 60
        self.frequency_retries[stream] = {
            "state": state,
            "delay": delay,
            "retry_at": time.monotonic() + delay,
        }

    async def silence_stream(self, stream):
        p = self.plugin
        if not stream or not p.config.enabled:
            return False
        revision = self.lease.revision_for(stream)
        route = p.store.data["routes"].get(stream, {})
        if not route.get("group_id"):
            return False
        if not p.stream_observation(stream):
            if not self._sleep_silent() or not await self._route_in_scope(stream, route):
                return False
            if p.store.data["routes"].get(stream) is not route or not self._sleep_silent():
                return False
        with contextlib.suppress(Exception):
            return await self._apply_adjust(stream, 0.0, revision=revision)
        return False

    async def frequency(self):
        p = self.plugin
        if not p.config.enabled:
            await self.restore()
            return
        routes = p.store.data["routes"]
        tracked = set(self.owned).union(self.lease.errors, p.store.data.get("frequency_adjust", {}))
        targets = {stream: None for stream in tracked - routes.keys()}
        targets.update(routes)
        for index in (
            self.users,
            self.means,
            self.status,
            self.summaries,
            self.frequency_retries,
            p.last_bot,
            p.greeting_retries,
        ):
            for stream in index.keys() - routes.keys():
                del index[stream]
        state = p.engine.state()
        block = state["current_block"]
        sleeping_silent = bool(state["sleeping"] and p.config.sleep_silence)
        day = block.get("reply_weight")
        if day is None or day < 0:
            day = getattr(p.config.weights, block["flexibility"])
        if sleeping_silent:
            day = 0
        elif state.get("low_energy"):
            day *= p.config.low_energy.weight

        async def sync(stream, route):
            try:
                await self.sync_route(stream, route, day, sleeping_silent)
            except Exception as exc:
                self.lease.failed(stream, type(exc).__name__)

        await run_routes(targets, sync)

    async def sync_route(self, stream, route, day, sleeping_silent):
        p = self.plugin
        if not p.store.data["routes"].get(stream, {}).get("group_id"):
            await self.restore(stream)
            return
        if not route:
            return
        revision = self.lease.revision_for(stream)
        await p.check_observation(route.get("platform", "qq"), route["group_id"])
        if p.store.data["routes"].get(stream) is not route:
            return
        observed = p.stream_observation(stream)
        state = (observed, sleeping_silent, day, route.get("seen_at"), route.get("message_id"))
        if observed:
            await self.sync_adjust(stream, 0.0, revision, state)
            return
        allowed = await self._route_in_scope(stream, route)
        weights = p.config.weights
        relation = None
        if allowed and weights.enabled and not sleeping_silent:
            now = p.engine.now()
            users = [
                uid
                for uid, at in self.users.get(stream, {}).items()
                if now - at < timedelta(minutes=weights.participant_window_minutes)
            ]
            relation = await optional_api(
                p.ctx,
                "zeyr.mai-circle.get_chat_weight",
                platform=route.get("platform", "qq"),
                user_ids=users,
                scope_kind="group",
            )
            allowed = await self._route_in_scope(stream, route)
        if (
            revision.is_set()
            or not p.config.enabled
            or p.store.data["routes"].get(stream) is not route
            or p.stream_observation(stream)
            or sleeping_silent != self._sleep_silent()
        ):
            return
        if not allowed or (not sleeping_silent and not weights.enabled):
            await self.restore(stream)
            return
        if sleeping_silent:
            await self.sync_adjust(stream, 0.0, revision, state)
            return
        weight = float((relation or {}).get("weight", 1))
        if weights.normalize_circle:
            mean = self.means.get(stream, 1)
            mean += weights.normalization_alpha * (weight - mean)
            self.means[stream] = mean
            weight /= mean
        desired = max(weights.min_adjust, min(weights.max_adjust, day * weight)) if day else 0
        await self.sync_adjust(stream, desired, revision, state)

    async def restore(self, only=None):
        if only is None:
            self.frequency_retries.clear()
        else:
            self.frequency_retries.pop(only, None)
        if only is None or only in self.owned or only in self.lease.errors or only in self.lease.checks:
            await self.lease.release(self.plugin.ctx, only)
        recorded = self.plugin.store.data.setdefault("frequency_adjust", {})
        for stream in (only,) if only is not None else list(recorded):
            if stream in recorded and stream not in self.owned:
                del recorded[stream]
                self.plugin.store.mark_dirty()

    async def finish_catchup(self, stream, key):
        plugin = self.plugin
        status = self.status[stream]
        if text := self.summaries.get(stream):
            appended = await plugin.ctx.maisaka.context.append(
                stream,
                [{"type": "text", "data": text}],
                visible_text=text,
                source_kind="sleep_catchup",
                replyable=False,
            )
            if not isinstance(appended, dict) or not appended.get("success"):
                raise ValueError("插卡失败")
            self.summaries.pop(stream, None)
        plugin.store.data["catchup_done"][key] = status
        plugin.store.data["catchup_retries"].pop(key, None)
        await plugin.store.commit()

    async def catchup(self, sleeping, previous, *, process=True):
        p = self.plugin
        now = p.engine.now()
        if sleeping:
            if not previous or not previous["sleeping"]:
                p.store.data["sleep_started_at"] = now.isoformat()
                p.store.data["catchup_pending"] = False
                p.store.data["catchup_retries"] = {}
                self.summaries.clear()
                await p.store.commit()
            return
        if previous and previous["sleeping"]:
            p.store.data["catchup_pending"] = True
            p.store.data["wake_at"] = now.isoformat()
            await p.store.commit()
        if not process or not p.store.data.get("catchup_pending"):
            return
        failed = False
        start = p.store.data.get("sleep_started_at")
        if not start or not p.config.catchup.enabled:
            p.store.data["catchup_pending"] = False
            await p.store.commit()
            return
        retries = p.store.data.setdefault("catchup_retries", {})

        async def process_route(stream, route):
            nonlocal failed

            def current():
                return (
                    p.config.enabled
                    and p.config.catchup.enabled
                    and p.store.data["routes"].get(stream) is route
                    and p.store.data.get("sleep_started_at") == start
                    and not p.stream_observation(stream)
                )

            async def allowed():
                return current() and await self._route_in_scope(stream, route) and current()

            key = f"{stream}:{start}"
            if key in p.store.data.setdefault("catchup_done", {}):
                return
            retry = retries.get(key, {})
            if retry.get("attempts", 0) >= MAX_ATTEMPTS:
                return
            if retry and parse(retry["retry_at"]) > p.engine.now():
                failed = True
                return
            try:
                if not await allowed():
                    return
                async with asyncio.timeout(p.config.catchup.timeout_seconds):
                    if stream in self.summaries:
                        await self.finish_catchup(stream, key)
                        return
                    response = await p.ctx.message.get_by_time_in_chat(
                        stream,
                        str(parse(start).timestamp()),
                        str(parse(p.store.data.get("wake_at") or now.isoformat()).timestamp()),
                        limit=p.config.catchup.max_messages,
                        limit_mode="latest",
                        filter_command=True,
                        filter_mai=True,
                        include_binary_data=False,
                    )
                    if isinstance(response, list):
                        rows = response
                    elif isinstance(response, dict) and response.get("success"):
                        rows = response.get("messages") or []
                    else:
                        raise ValueError("历史读取失败")
                    fetched_count = len(rows)
                    filtered = await confirmed_api(p.ctx, "zeyr.mai-circle.filter_humans", messages=rows)
                    if filtered:
                        rows = filtered["messages"]
                    valid = [
                        row
                        for row in rows
                        if row.get("processed_plain_text")
                        and not str(row["processed_plain_text"]).startswith("/")
                        and not row.get("is_bot")
                        and not row.get("is_self")
                        and not (
                            p.own_user_id and identity(row)[0] == "qq" and identity(row)[1] == p.own_user_id
                        )
                    ]
                    count = len(valid)
                    if not current():
                        return
                    if count >= p.config.catchup.min_messages:
                        material = json.dumps(
                            [
                                {"user": identity(row)[1], "text": row["processed_plain_text"]}
                                for row in valid
                            ],
                            ensure_ascii=False,
                        )[-p.config.catchup.max_chars :]
                        generated = await p.ctx.llm.generate(
                            render(p.config.catchup.instruction, material=material),
                            model=p.config.catchup.model_task,
                        )
                        if not await allowed():
                            return
                        if not isinstance(generated, dict) or not generated.get("success"):
                            raise ValueError("摘要失败")
                        text = str(generated.get("response") or generated.get("text") or "")[
                            : p.config.catchup.summary_chars
                        ]
                        if not text:
                            raise ValueError("摘要为空")
                        self.summaries[stream] = text
                    self.status[stream] = {
                        "at": now.isoformat(),
                        "messages_read": count,
                        "truncated": fetched_count >= p.config.catchup.max_messages,
                    }
                    await self.finish_catchup(stream, key)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not current():
                    return
                pending = backoff(retry, p.engine.now())
                if not pending:
                    self.summaries.pop(stream, None)
                failed |= pending
                retries[key] = retry
                await p.store.commit()
                p.ctx.logger.warning(
                    "会话 %s 补课失败（%s，第 %d 次），%s",
                    stream,
                    type(exc).__name__,
                    retry["attempts"],
                    "稍后重试" if pending else "本次睡眠不再重试",
                )

        await run_routes(p.store.data["routes"], process_route)
        if not failed:
            p.store.data["catchup_pending"] = False
            self.summaries.clear()
            await p.store.commit()
