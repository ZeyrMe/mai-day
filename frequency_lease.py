"""Serialize local frequency ownership and recover the host value on handoff."""

import asyncio
import math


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


class FrequencyLease:
    def __init__(self):
        self.owned = {}
        self.lock = asyncio.Lock()
        self.revision = 0

    async def apply(self, ctx, stream, desired, *, revision=None, handoff=None):
        async with self.lock:
            if revision is not None and revision != self.revision:
                return False
            try:
                if stream not in self.owned and handoff and not await handoff(stream):
                    return False
                current = await ctx.frequency.get_adjust(stream)
                if not current.get("success"):
                    return False
                value = float(current["value"])
                prior = self.owned.get(stream)
                original = prior[0] if prior and math.isclose(value, prior[1]) else value
                # Keep the tentative lease if RPC delivery is uncertain, so restore can reconcile it.
                self.owned[stream] = (original, desired)
                if math.isclose(value, desired):
                    return True
                sent = await ctx.frequency.set_adjust(stream, desired)
                if sent.get("success"):
                    return True
                if prior is None:
                    self.owned.pop(stream, None)
                else:
                    self.owned[stream] = prior
            except Exception:
                pass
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
                    current = await ctx.frequency.get_adjust(stream)
                    if not current.get("success"):
                        complete = False
                        continue
                    value = float(current["value"])
                    if math.isclose(value, written) and not math.isclose(value, original):
                        sent = await ctx.frequency.set_adjust(stream, original)
                        if not sent.get("success"):
                            complete = False
                            continue
                except Exception:
                    complete = False
                    continue
                self.owned.pop(stream, None)
            return complete
