"""Serialize local frequency ownership and recover the host value on handoff."""

import asyncio
import logging
import math
import time


async def peer_state(ctx, name, **kwargs):
    """An absent API yields {}; an unavailable registered peer yields None."""
    if not hasattr(ctx, "api"):
        return {}
    try:
        async with asyncio.timeout(1.2):
            if not await ctx.api.get(name, version="1"):
                return {}
            response = await ctx.api.call(name, version="1", **kwargs)
        while isinstance(response, dict) and response.get("success") and "result" in response:
            response = response["result"]
        if isinstance(response, dict) and response.get("success"):
            return response.get("data")
    except Exception:
        pass
    return None


async def yield_peer(ctx, plugin, stream):
    state = await peer_state(ctx, f"zeyr.{plugin}.yield_frequency", stream_id=stream)
    return state is not None and bool(state.get("released", True))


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
    return adjust_value(await ctx.frequency.get_adjust(stream))


async def write_adjust(ctx, stream, value):
    sent = await ctx.frequency.set_adjust(stream, value)
    if sent is not True and not (isinstance(sent, dict) and sent.get("success")):
        return False
    # MaiBot can acknowledge a write before a cold chat runtime exists.
    observed = await read_adjust(ctx, stream)
    return math.isclose(observed, value)


class FrequencyLease:
    def __init__(self):
        self.owned = {}
        self.lock = asyncio.Lock()
        self.revision = 0
        self.errors = {}
        self._warned_at = {}

    def failed(self, stream, reason):
        self.errors[stream] = reason
        now = time.monotonic()
        if now - self._warned_at.get(stream, float("-inf")) >= 60:
            logging.getLogger(__name__).warning("会话 %s 的频率协调失败：%s", stream, reason)
            self._warned_at[stream] = now

    def succeeded(self, stream):
        self.errors.pop(stream, None)
        self._warned_at.pop(stream, None)

    async def apply(self, ctx, stream, desired, *, revision=None, handoff=None):
        async with self.lock:
            if revision is not None and revision != self.revision:
                return False
            try:
                if stream not in self.owned and handoff and not await handoff(stream):
                    self.failed(stream, "等待其他插件交还频率控制")
                    return False
                value = await read_adjust(ctx, stream)
                prior = self.owned.get(stream)
                original = prior[0] if prior and math.isclose(value, prior[1]) else value
                # Keep the tentative lease if RPC delivery is uncertain, so restore can reconcile it.
                self.owned[stream] = (original, desired)
                if math.isclose(value, desired) or await write_adjust(ctx, stream, desired):
                    self.succeeded(stream)
                    return True
                self.failed(stream, "写入后读回的倍率与目标不一致")
                if prior is None:
                    self.owned.pop(stream, None)
                else:
                    self.owned[stream] = prior
            except Exception as exc:
                self.failed(stream, str(exc) or type(exc).__name__)
            return False

    async def release(self, ctx, only=None):
        async with self.lock:
            self.revision += 1
            complete = True
            for stream in [only] if only else list(self.owned):
                prior = self.owned.get(stream)
                if prior is None:
                    continue
                original, written = prior
                try:
                    value = await read_adjust(ctx, stream)
                    if math.isclose(value, written) and not math.isclose(value, original):
                        if not await write_adjust(ctx, stream, original):
                            self.failed(stream, "恢复原倍率后读回不一致")
                            complete = False
                            continue
                except Exception as exc:
                    self.failed(stream, str(exc) or type(exc).__name__)
                    complete = False
                    continue
                self.owned.pop(stream, None)
                self.succeeded(stream)
            return complete
