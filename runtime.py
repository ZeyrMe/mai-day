"""Local SDK boundary helpers; vendored so every repository installs independently."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
from collections import OrderedDict
from copy import deepcopy
from pathlib import Path
from string import Formatter
from threading import Lock
from typing import Any


def result(data: Any = None, *, error: str = "") -> dict:
    return {
        "schema_version": 1,
        "success": not bool(error),
        "data": data,
        "error": error,
        "content": error or json.dumps(data, ensure_ascii=False),
    }


def render(template: str, **values: Any) -> str:
    # Only plain named fields; never execute expressions or traverse Python objects.
    fields = [field for _, field, _, _ in Formatter().parse(template) if field is not None]
    if any(not re.fullmatch(r"[a-z_]+", field) for field in fields):
        raise ValueError("模板只支持 {name} 形式的命名字段")
    return template.format_map({key: str(value) for key, value in values.items()})


def item_text(items: list[dict]) -> str:
    return "\n".join(
        str(part.get("text", ""))
        for item in items
        if item.get("item_type") == "UserMessageItem"
        and not str(item.get("meta", {}).get("item_id", "")).startswith("zeyr:")
        for part in item.get("parts", [])
        if part.get("type") == "text"
    )


def inject(kwargs: dict, plugin_id: str, text: str, limit: int) -> dict:
    if not text or limit <= 0:
        return {"action": "continue", "modified_kwargs": kwargs}
    headings = {
        "mai-day": "你此刻的作息背景（仅背景感知，不必每句都提）：",
        "mai-profile": "人设参考：",
        "mai-circle": "当前对话人物关系参考：",
        "mai-calendar": "日历参考：",
        "mai-insights": "见闻参考：",
    }
    heading = headings.get(plugin_id, "背景参考：")
    if "items" in kwargs:
        if plugin_id == "mai-day":
            heading = "你此刻的作息背景（仅自然感知，无需每句主动提及）："
        # Context Items v1, not OpenAI wire messages. Replace only our own transient item.
        if kwargs.get("item_schema_version", 1) != 1:
            return {"action": "continue", "modified_kwargs": kwargs}
        identity = f"zeyr:{plugin_id}:context"
        items = [item for item in kwargs["items"] if item.get("meta", {}).get("item_id") != identity]
        peer_texts = {
            item.get("meta", {}).get("item_id"): "".join(
                str(part.get("text", "")) for part in item.get("parts", []) if part.get("type") == "text"
            )
            for item in items
            if str(item.get("meta", {}).get("item_id", "")).startswith("zeyr:")
        }
        text = budget_hint(plugin_id, heading + " ".join(text.split()), limit + len(heading), peer_texts)
        if len(text) <= len(heading):
            text = ""
        index = next(
            (pos for pos, item in enumerate(items) if item.get("item_type") != "SystemMessageItem"),
            len(items),
        )
        if text:
            items.insert(
                index,
                {
                    "item_type": "SystemMessageItem",
                    "meta": {
                        "item_id": identity,
                        "logical_turn_id": None,
                        "timestamp": "1970-01-01T00:00:00+00:00",
                    },
                    "parts": [{"type": "text", "text": text}],
                },
            )
        kwargs = {**kwargs, "items": items}
    else:
        lines = [line for line in kwargs.get("extra_prompt", "").split("\n") if not line.startswith(heading)]
        peers = {
            f"zeyr:{name}:context": line
            for name, prefix in headings.items()
            for line in lines
            if line.startswith(prefix)
        }
        hint = budget_hint(plugin_id, heading + " ".join(text.split()), limit + len(heading), peers)
        if len(hint) > len(heading):
            lines.append(hint)
        kwargs = {**kwargs, "extra_prompt": "\n".join(filter(None, lines))}
    return {"action": "continue", "modified_kwargs": kwargs}


def budget_hint(plugin_id: str, text: str, limit: int, peers: dict) -> str:
    day_size = len(peers.get("zeyr:mai-day:context", ""))
    reserve = max(0, 60 - day_size) if plugin_id != "mai-day" else 0
    remaining = max(0, 360 - sum(map(len, peers.values())) - reserve)
    return text[: min(limit, remaining)]


def identity(message: dict) -> tuple[str, str, str, str]:
    info = message.get("message_info") or {}
    user = info.get("user_info") or {}
    group = info.get("group_info") or {}
    return (
        str(message.get("platform") or user.get("platform") or ""),
        str(user.get("user_id") or ""),
        str(group.get("group_id") or ""),
        str(message.get("session_id") or message.get("stream_id") or ""),
    )


class RecentMessages:
    """Bounded transient message index. No chat text is persisted by this helper."""

    def __init__(self, limit: int = 256):
        self.limit = limit
        self.rows: OrderedDict[str, dict] = OrderedDict()

    def add(self, message: dict) -> None:
        key = str(message.get("message_id") or "")
        if key:
            self.rows[key] = message
            self.rows.move_to_end(key)
            while len(self.rows) > self.limit:
                self.rows.popitem(last=False)

    def matched(self, kwargs: dict) -> list[dict]:
        session = str(kwargs.get("session_id") or kwargs.get("stream_id") or "")
        anchor = str(kwargs.get("reply_message_id") or "")
        if anchor in self.rows:
            return [self.rows[anchor]]
        text = item_text(kwargs.get("items", []))
        return [
            message
            for key, message in self.rows.items()
            if (session and identity(message)[3] == session) or key in text
        ][-20:]


class StateFile:
    """Atomic replace: a corrupt file raises instead of silently erasing a life timeline."""

    def __init__(self, path: Path, initial: dict):
        self.path = path
        self.data = json.loads(json.dumps(initial))
        self.dirty = False
        self._write_lock = asyncio.Lock()
        self._disk_lock = Lock()
        self._revision = 0
        self._written = 0
        if path.exists():
            loaded = json.loads(path.read_text())
            if loaded.get("schema_version") != initial["schema_version"]:
                raise ValueError("不支持的状态文件版本")
            self.data.update(loaded)

    def save(self) -> None:
        self._revision += 1
        self._write_revision(self._revision, self.data)
        self.dirty = False

    def mark_dirty(self) -> None:
        self.dirty = True

    async def flush(self) -> None:
        async with self._write_lock:
            if not self.dirty:
                return
            snapshot = deepcopy(self.data)
            self.dirty = False
            self._revision += 1
            write = asyncio.create_task(asyncio.to_thread(self._write_revision, self._revision, snapshot))
            try:
                await asyncio.shield(write)
            except BaseException:
                self.dirty = True
                if not write.done():
                    await write
                raise

    async def commit(self) -> None:
        self.mark_dirty()
        await self.flush()

    def _write_revision(self, revision, data):
        with self._disk_lock:
            if revision > self._written:
                self._write(data)
                self._written = revision

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".state-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(data, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)


async def optional_api(ctx: Any, full_name: str, **kwargs: Any) -> Any:
    try:
        async with asyncio.timeout(0.4):
            if not await ctx.api.get(full_name, version="1"):
                return None
            payload = await ctx.api.call(full_name, version="1", **kwargs)
        # Installed SDK exposes Host's outer success/result envelope.
        while isinstance(payload, dict) and "result" in payload and "schema_version" not in payload:
            if not payload.get("success", False):
                return None
            payload = payload["result"]
        if not isinstance(payload, dict) or not payload.get("success"):
            return None
        return payload.get("data")
    except (Exception, TimeoutError):
        return None


class PeerRejected(RuntimeError):
    """The peer processed this request and returned a business refusal."""


async def confirmed_api(
    ctx: Any, full_name: str, *, timeout_seconds: float = 1.2, require_data: bool = False, **kwargs: Any
) -> Any:
    """Absent optional peer returns None; an installed but failed peer is retryable."""
    if not hasattr(ctx, "api"):
        return None
    async with asyncio.timeout(timeout_seconds):
        if not await ctx.api.get(full_name, version="1"):
            return None
        payload = await ctx.api.call(full_name, version="1", **kwargs)
    while isinstance(payload, dict) and "result" in payload and "schema_version" not in payload:
        if not payload.get("success"):
            raise RuntimeError("Peer transport failed: " + full_name)
        payload = payload["result"]
    if isinstance(payload, dict) and payload.get("schema_version") == 1 and payload.get("success") is False:
        raise PeerRejected("Peer refused request: " + full_name)
    if not isinstance(payload, dict) or not payload.get("success"):
        raise RuntimeError("Peer operation failed: " + full_name)
    if require_data and payload.get("data") is None:
        raise RuntimeError("Peer returned no data: " + full_name)
    return payload.get("data")


def send_succeeded(response: Any) -> bool:
    """SDK text() returns bool or SendResult, which has no success field."""
    return response is True or (isinstance(response, dict) and response.get("sent") is True)


def send_receipt(response: Any, fallback: str) -> str:
    return str(response.get("message_id") or fallback) if isinstance(response, dict) else fallback


async def service_output(ctx: Any, operation: Any, *args: Any, kind="text", **kwargs: Any) -> Any:
    """Authorize one mechanical send without turning it into role activity."""
    stream = str(args[-1])
    text = str(args[0]) if kind == "text" else ""
    extra = {}
    if kind == "image":
        content = args[0] if len(args) == 2 else args[:-1]
        if not isinstance(content, str):
            content = json.dumps(content, sort_keys=True, separators=(",", ":"))
        extra["image_sha256"] = hashlib.sha256(content.encode()).hexdigest()
    grant = await optional_api(
        ctx, "zeyr.mai-day.authorize_service_send", stream_id=stream, text=text, kind=kind, **extra
    )
    grant_id = str((grant or {}).get("grant_id") or "")
    try:
        return await operation(*args, service_output=True, service_grant_id=grant_id, **kwargs)
    finally:
        await optional_api(
            ctx,
            "zeyr.mai-day.revoke_service_send",
            stream_id=stream,
            text=text,
            kind=kind,
            grant_id=grant_id,
        )


async def service_send(ctx: Any, text: str, stream_id: str, **kwargs: Any) -> Any:
    return await service_output(ctx, ctx.send.text, text, stream_id, **kwargs)


async def service_send_image(ctx: Any, image_base64: str, stream_id: str, **kwargs: Any) -> Any:
    return await service_output(ctx, ctx.send.image, image_base64, stream_id, kind="image", **kwargs)
