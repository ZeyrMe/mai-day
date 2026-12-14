"""Serialize local frequency ownership and recover the host value on handoff."""

import asyncio
import logging
import math
import time
from contextlib import AsyncExitStack
from weakref import WeakValueDictionary


async def peer_state(ctx, name, **kwargs):
    """An absent API yields {}; an unavailable registered peer yields None."""
    if not hasattr(ctx, "api"):
        return {}
    try:
        async with asyncio.timeout(1.2):
            if not await ctx.api.get(name, version="1"):
                return {}
            response = await ctx.api.call(name, version="1", **kwargs)
        while isinstance(response, dict) and response.get("success") is True and "result" in response:
            response = response["result"]
        if isinstance(response, dict) and response.get("success") is True:
            data = response.get("data")
            return data if isinstance(data, dict) and data else None
    except Exception:
        pass
    return None


async def yield_peer(ctx, plugin, stream):
    state = await peer_state(ctx, f"zeyr.{plugin}.yield_frequency", stream_id=stream)
    return state == {} or (state is not None and state.get("released") is True)


def adjust_value(response):
    """Accept SDK-unwrapped numbers and legacy Host envelopes, including zero."""
    if isinstance(response, dict):
        if response.get("success") is not True:
            raise ValueError("宿主未能读取发言倍率")
        response = response.get("value")
    if isinstance(response, bool) or not isinstance(response, (int, float)):
        raise ValueError("宿主返回了无效的发言倍率")
    value = float(response)
    if not math.isfinite(value) or value < 0:
        raise ValueError("宿主返回了无效的发言倍率")
    return value


async def read_adjust(ctx, stream):
    async with asyncio.timeout(1.2):
        return adjust_value(await ctx.frequency.get_adjust(stream))


async def write_adjust(ctx, stream, value):
    async with asyncio.timeout(1.2):
        sent = await ctx.frequency.set_adjust(stream, value)
    if sent is not True and not (isinstance(sent, dict) and sent.get("success")):
        return False
    # MaiBot can acknowledge a write before a cold chat runtime exists.
    observed = await read_adjust(ctx, stream)
    return math.isclose(observed, value)


class FrequencyLease:
    def __init__(self):
        self.owned = {}
        self.pending = {}
        self.locks = WeakValueDictionary()
        self.checks = WeakValueDictionary()
        self.revision = 0
        self.errors = {}
        self._warned_at = {}
        self.journal = None

    async def recover(self, ctx):
        from .runtime import StateFile

        self.journal = StateFile(
            ctx.paths.data_dir / "frequency-leases.json", {"schema_version": 1, "owned": {}, "pending": {}}
        )
        self.owned = {
            stream: (adjust_value(original), adjust_value(written))
            for stream, (original, written) in self.journal.data["owned"].items()
        }
        self.pending = {
            stream: adjust_value(value)
            for stream, value in self.journal.data["pending"].items()
            if stream in self.owned
        }
        return await self.release(ctx)

    async def persist(self):
        if self.journal is not None:
            self.journal.data["owned"] = dict(self.owned)
            self.journal.data["pending"] = dict(self.pending)
            await self.journal.commit()

    def matches(self, stream, value):
        prior = self.owned.get(stream)
        return prior is not None and (
            math.isclose(value, prior[1])
            or (stream in self.pending and math.isclose(value, self.pending[stream]))
        )

    def failed(self, stream, reason):
        self.errors[stream] = reason
        now = time.monotonic()
        if now - self._warned_at.get(stream, float("-inf")) >= 60:
            logging.getLogger(__name__).warning("会话 %s 的频率协调失败：%s", stream, reason)
            self._warned_at[stream] = now

    def succeeded(self, stream):
        self.errors.pop(stream, None)
        self._warned_at.pop(stream, None)

    def revision_for(self, stream):
        return self.checks.setdefault(stream, asyncio.Event())

    async def apply(self, ctx, stream, desired, *, revision=None, handoff=None):
        async with self.locks.setdefault(stream, asyncio.Lock()):
            if isinstance(revision, asyncio.Event):
                if revision.is_set():
                    return False
            elif revision is not None and revision != self.revision:
                return False
            try:
                if stream not in self.owned and handoff and not await handoff(stream):
                    self.failed(stream, "等待其他插件交还频率控制")
                    return False
                value = await read_adjust(ctx, stream)
                prior = self.owned.get(stream)
                tracked = self.matches(stream, value)
                original = prior[0] if tracked else value
                if not math.isclose(value, desired):
                    self.owned[stream] = (original, value)
                    self.pending[stream] = desired
                    await self.persist()
                    if not await write_adjust(ctx, stream, desired):
                        self.pending.pop(stream)
                        if not tracked:
                            self.owned.pop(stream)
                        self.failed(stream, "写入后读回的倍率与目标不一致")
                        await self.persist()
                        return False
                if (
                    prior != (original, desired)
                    or stream in self.pending
                    or (self.journal and self.journal.dirty)
                ):
                    self.owned[stream] = (original, desired)
                    self.pending.pop(stream, None)
                    await self.persist()
                self.succeeded(stream)
                return True
            except Exception as exc:
                self.failed(stream, str(exc) or type(exc).__name__)
            return False

    async def release(self, ctx, only=None):
        async with AsyncExitStack() as locks:
            streams = (
                [only]
                if only is not None
                else sorted(set(self.owned).union(self.locks, self.errors, self.checks))
            )
            for stream in streams:
                await locks.enter_async_context(self.locks.setdefault(stream, asyncio.Lock()))
            for stream in streams:
                if check := self.checks.pop(stream, None):
                    check.set()
                if stream not in self.owned:
                    self.succeeded(stream)
            streams = [stream for stream in streams if stream in self.owned]
            if not streams:
                return True
            self.revision += 1

            async def restore(stream):
                original = self.owned[stream][0]
                try:
                    value = await read_adjust(ctx, stream)
                    if self.matches(stream, value) and not math.isclose(value, original):
                        if not await write_adjust(ctx, stream, original):
                            self.failed(stream, "恢复原倍率后读回不一致")
                            return
                except Exception as exc:
                    self.failed(stream, str(exc) or type(exc).__name__)
                    return
                self.owned.pop(stream, None)
                self.pending.pop(stream, None)
                self.succeeded(stream)

            for index in range(0, len(streams), 4):
                await asyncio.gather(*(restore(stream) for stream in streams[index : index + 4]))
            await self.persist()
            return all(stream not in self.owned for stream in streams)
