"""Background catch-up and reversible single-writer frequency coordination."""

import asyncio
import contextlib
import json
from datetime import timedelta

from .engine import parse
from .frequency_lease import FrequencyLease, yield_peer
from .runtime import confirmed_api, identity, optional_api, render

MAX_ATTEMPTS = 4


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

    async def _apply_adjust(self, stream, desired, *, revision=None):
        p = self.plugin
        if await self.lease.apply(p.ctx, stream, desired, handoff=self.take_frequency, revision=revision):
            p.store.data.setdefault("frequency_adjust", {})[stream] = desired
            return True
        return False

    async def silence_stream(self, stream):
        p = self.plugin
        revision = self.lease.revision
        if not stream or not p.config.enabled:
            return False
        route = p.store.data["routes"].get(stream, {})
        if not route.get("group_id"):
            return False
        is_obs = p.stream_observation(stream)
        state = p.engine.state()
        if not is_obs and not (
            state["sleeping"]
            and p.config.sleep_silence
            and await p.target_in_scope(
                route.get("platform", "qq"), route.get("group_id", ""), route.get("user_id", ""), stream
            )
        ):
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
        for stream in set(self.owned).union(p.store.data.get("frequency_adjust", {})) - routes.keys():
            await self.restore(stream)
        for index in (self.users, self.means, self.status, p.last_bot):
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
        for stream, route in list(p.store.data["routes"].items()):
            if not route.get("group_id"):
                await self.restore(stream)
                continue
            await p.check_observation(route.get("platform", "qq"), route["group_id"])
            is_obs = p.stream_observation(stream)
            if is_obs:
                await self._apply_adjust(stream, 0.0)
                continue
            if not await p.target_in_scope(
                route.get("platform", "qq"), route.get("group_id", ""), route.get("user_id", ""), stream
            ):
                await self.restore(stream)
                continue
            if sleeping_silent:
                await self._apply_adjust(stream, 0.0)
                continue
            if not p.config.weights.enabled:
                await self.restore(stream)
                continue
            now = p.engine.now()
            users = [
                uid
                for uid, at in self.users.get(stream, {}).items()
                if now - at < timedelta(minutes=p.config.weights.participant_window_minutes)
            ]
            relation = await optional_api(
                p.ctx,
                "zeyr.mai-circle.get_chat_weight",
                platform=route.get("platform", "qq"),
                user_ids=users,
                scope_kind="group",
            )
            weight = float((relation or {}).get("weight", 1))
            if p.config.weights.normalize_circle:
                mean = self.means.get(stream, 1)
                mean += p.config.weights.normalization_alpha * (weight - mean)
                self.means[stream] = mean
                weight /= mean
            desired = (
                max(p.config.weights.min_adjust, min(p.config.weights.max_adjust, day * weight)) if day else 0
            )
            await self._apply_adjust(stream, desired)

    async def restore(self, only=None):
        if only is None or only in self.owned:
            await self.lease.release(self.plugin.ctx, only)
        recorded = self.plugin.store.data.setdefault("frequency_adjust", {})
        for stream in list(recorded):
            if (not only or only == stream) and stream not in self.owned:
                del recorded[stream]
                self.plugin.store.mark_dirty()

    async def catchup(self, sleeping, previous, *, process=True):
        p = self.plugin
        now = p.engine.now()
        if sleeping:
            if not previous or not previous["sleeping"]:
                p.store.data["sleep_started_at"] = now.isoformat()
                p.store.data["catchup_pending"] = False
                p.store.data["catchup_retries"] = {}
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
        for stream, route in list(p.store.data["routes"].items()):
            key = f"{stream}:{start}"
            if key in p.store.data.setdefault("catchup_done", {}):
                continue
            retry = retries.get(key, {})
            if retry.get("attempts", 0) >= MAX_ATTEMPTS:
                continue
            if retry and parse(retry["retry_at"]) > p.engine.now():
                failed = True
                continue
            try:
                if p.stream_observation(stream) or not await p.target_in_scope(
                    route.get("platform", "qq"), route.get("group_id", ""), route.get("user_id", ""), stream
                ):
                    continue
                async with asyncio.timeout(p.config.catchup.timeout_seconds):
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
                    self.status[stream] = {
                        "at": now.isoformat(),
                        "messages_read": count,
                        "truncated": fetched_count >= p.config.catchup.max_messages,
                    }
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
                        if not isinstance(generated, dict) or not generated.get("success"):
                            raise ValueError("摘要失败")
                        text = str(generated.get("response") or generated.get("text") or "")[
                            : p.config.catchup.summary_chars
                        ]
                        if not text:
                            raise ValueError("摘要为空")
                        appended = await p.ctx.maisaka.context.append(
                            stream,
                            [{"type": "text", "data": text}],
                            visible_text=text,
                            source_kind="sleep_catchup",
                            replyable=False,
                        )
                        if not isinstance(appended, dict) or not appended.get("success"):
                            raise ValueError("插卡失败")
                    p.store.data["catchup_done"][key] = self.status[stream]
                    retries.pop(key, None)
                    await p.store.commit()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                pending = backoff(retry, p.engine.now())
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
        if not failed:
            p.store.data["catchup_pending"] = False
            await p.store.commit()
