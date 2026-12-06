"""Optional narrative generation; factual schedules and user edits remain authoritative."""

import asyncio
import json
from datetime import timedelta

from .engine import format_anchor, parse
from .llm_json import strip_json_fence
from .runtime import optional_api, render


def parse_json_object(raw: str) -> dict:
    data = json.loads(strip_json_fence(raw))
    if not isinstance(data, dict):
        raise ValueError("模型输出须为 JSON 对象")
    return data


def truncate_summary(text: str, limit: int = 80) -> str:
    clean = str(text or "").strip()
    if not clean:
        raise ValueError("故事摘要不能为空")
    if len(clean) <= limit:
        return clean
    clipped = clean[:limit]
    for mark in ("。", "！", "？", "；", ".", "!", "?", ";"):
        idx = clipped.rfind(mark)
        if idx >= limit // 2:
            return clipped[: idx + 1].strip()
    return clipped.rstrip("，,、 ")


class NarrativeMixin:
    @staticmethod
    def narrative_calendar(context):
        return {
            key: context[key]
            for key in (
                "date",
                "day_kind",
                "is_workday",
                "valid",
                "lunar",
                "solar_term",
                "events_today",
                "upcoming_events",
            )
            if key in (context or {})
        }

    async def narrative_background(self):
        host = ""
        try:
            async with asyncio.timeout(2):
                response = await self.ctx.config.get("personality.personality", "")
                host = (
                    str(response.get("value") or "")
                    if isinstance(response, dict)
                    else response
                    if isinstance(response, str)
                    else ""
                )
        except Exception:
            pass
        profile = await optional_api(self.ctx, "zeyr.mai-profile.get_snapshot")
        entries = [row for row in (profile or {}).get("entries", []) if row.get("status") == "public"]
        return {"host_personality": host[:4000], "public_profile": entries}

    def recent_stories(self, now=None):
        now = now or self.engine.now()
        rows = [
            row
            for row in self.store.data.get("block_stories", {}).values()
            if row.get("end") and parse(row["end"]) <= now and now - parse(row["end"]) <= timedelta(days=1)
        ]
        return sorted(rows, key=lambda row: row["end"])[-2:]

    def narrative_hint(self, state, turn_id="", *, consume: bool = True):
        if self.config.hint_chars <= 0:
            return ""
        block = state.get("current_block")
        if not block:
            return state.get("anchor", "")
        status = state.get("status", "")
        key = state.get("hint_key")
        if key and status:
            now = parse(state["now"])
            existing = self.store.data.get("hint_windows", {})
            window = existing.get(key)
            expired = bool(
                window
                and state.get("hint_minutes")
                and now - parse(window["first_at"]) >= timedelta(minutes=state["hint_minutes"])
            )
            seen = bool(window and turn_id and turn_id in window["turns"])
            exhausted = expired or (
                not seen and len(window["turns"] if window else []) >= state["hint_max_turns"]
            )
            if exhausted:
                status = ""
            elif consume and not seen:
                counters = {
                    k: v for k, v in existing.items() if now - parse(v["first_at"]) < timedelta(days=2)
                }
                current_window = counters.setdefault(key, {"first_at": now.isoformat(), "turns": []})
                turns = current_window["turns"]
                turns.append(turn_id or f"request:{len(turns)}")
                self.store.data["hint_windows"] = counters
                self.store.mark_dirty()
        current = format_anchor(
            self.config.anchor_template,
            block["title"],
            block.get("intent", ""),
            status,
            self.config.hint_chars,
        )
        stories = self.recent_stories()
        return "。".join(filter(None, [current, *(row["summary"] for row in stories)]))

    def polish_open_blocks(self, plan, proposals):
        cfg = self.config.daily_polish
        revised, planned = [], set()
        for row in plan["blocks"]:
            value = proposals.get(row["id"])
            if row["sleeping"] or row["flexibility"] != "open":
                revised.append(row)
                continue
            if isinstance(value, str) and value.strip():
                revised.append({**row, "intent": value.strip()[:100]})
                planned.add(row["id"])
                continue
            start, end = parse(row["start"]), parse(row["end"])
            total = int((end - start).total_seconds() / 60)
            minimum = cfg.min_segment_minutes
            valid = (
                isinstance(value, list)
                and 1 <= len(value) <= 3
                and (len(value) == 1 or total >= cfg.min_split_minutes)
                and total >= (len(value) if isinstance(value, list) else 1) * minimum
            )
            valid = valid and all(
                isinstance(part, dict)
                and isinstance(part.get("title"), str)
                and part["title"].strip()
                and isinstance(part.get("intent"), str)
                and part["intent"].strip()
                and type(part.get("minutes")) is int
                and 0 < part["minutes"] <= 1440
                for part in value
            )
            if not valid:
                revised.append(row)
                continue
            weights = [part["minutes"] for part in value]
            spare = total - minimum * len(value)
            lengths = [minimum + spare * weight // sum(weights) for weight in weights]
            # Integer remainder stays in the final segment; every minute remains covered.
            lengths[-1] += total - sum(lengths)
            cursor = start
            for index, (part, minutes) in enumerate(zip(value, lengths)):
                finish = end if index == len(value) - 1 else cursor + timedelta(minutes=minutes)
                revised.append(
                    {
                        **row,
                        "id": row["id"] if len(value) == 1 else f"{row['id']}:segment:{index}",
                        "source_id": row.get("source_id", row["id"]),
                        "title": part["title"].strip()[:60],
                        "intent": part["intent"].strip()[:100],
                        "start": cursor.isoformat(),
                        "end": finish.isoformat(),
                    }
                )
                cursor = finish
            planned.add(row["id"])
        plan["blocks"] = revised
        # Once an open block has a deliberate activity, a random micro event must not override it.
        plan["sampled_changes"] = [
            change
            for change in plan.get("sampled_changes", [])
            if not (change["block_id"] in planned and "duration_minutes" in change)
        ]

    async def generate_block_story(self, block):
        key = block["id"]
        if self.store.data.get("block_stories", {}).get(key, {}).get("locked_by_user"):
            raise ValueError("该故事已由你编辑锁定，请直接编辑保存")
        if block.get("sleeping") or parse(block["end"]) > self.engine.now():
            raise ValueError("仅能补写已结束的非睡眠时段")
        cfg = self.config.story_backfill
        context, todos = await asyncio.gather(
            optional_api(self.ctx, "zeyr.mai-calendar.get_day_context", date=block["start"][:10]),
            optional_api(
                self.ctx, "zeyr.mai-calendar.get_schedulable_todos", date=block["start"][:10], days=2
            ),
        )
        events = [
            self.sanitize_projection(row)
            for row in self.store.data["events"]
            if block["start"] <= row["at"] <= block["end"]
            and row.get("kind") in ("shared", "self_note", "calendar_updated")
        ]
        # Cross-chat event text is private to that conversation; only expose panel self_notes and public shares.
        events = [
            {
                "kind": row["kind"],
                "at": row["at"],
                **(
                    {"text": str(row.get("text") or "")[:120]}
                    if (
                        row.get("kind") == "shared"
                        or (row.get("kind") == "self_note" and not row.get("stream_id"))
                    )
                    else {}
                ),
            }
            for row in events
        ]
        routes = self.store.data.get("routes", {}).values()
        material = {
            "background": await self.narrative_background(),
            "block": self.sanitize_projection(block),
            "previous_stories": [row["summary"] for row in self.recent_stories(parse(block["start"]))],
            "events": events[-30:],
            "active_chats": sum(
                block["start"] <= str(row.get("human_at", "")) <= block["end"] for row in routes
            ),
            "calendar": self.narrative_calendar(context),
            "appointments": [
                {"start": row["start"], "end": row["end"], "ownership": row.get("ownership", "")}
                for row in (todos or {}).get("items", [])
                if row.get("start")
                and row.get("end")
                and block["start"] < row["end"]
                and row["start"] < block["end"]
            ],
        }
        async with asyncio.timeout(cfg.timeout_seconds):
            response = await self.ctx.llm.generate(
                render(cfg.instruction, material=json.dumps(material, ensure_ascii=False)),
                model=cfg.model_task,
            )
        data = parse_json_object(response.get("response") or response.get("text") or "")
        raw_summary = data.get("summary")
        if not isinstance(raw_summary, str):
            raise ValueError("故事输出须为 JSON，summary 为字符串")
        summary = truncate_summary(raw_summary, 80)
        story = {
            "block_id": key,
            "start": block["start"],
            "end": block["end"],
            "summary": summary,
            "mood": str(data.get("mood") or "")[:30],
            "locked_by_user": False,
        }
        # A user may save while the model is running. Never replace that edit.
        current = self.store.data.setdefault("block_stories", {}).get(key)
        if current and current.get("locked_by_user"):
            return current
        self.store.data["block_stories"][key] = story
        self.store.mark_dirty()
        await self.store.commit()
        return story

    async def backfill_stories(self):
        cfg = self.config.story_backfill
        if not self.story_backfill_enabled():
            return
        for event in list(self.store.data["events"]):
            if not self.config.enabled or not self.story_backfill_enabled():
                return
            block = event.get("block", {})
            key = block.get("id")
            if (
                event["kind"] != "block_end"
                or not key
                or block.get("sleeping")
                or block.get("manual")
                or str(key).endswith(":micro")
            ):
                continue
            if (parse(block["end"]) - parse(block["start"])).total_seconds() < cfg.min_block_minutes * 60:
                continue
            if key in self.store.data.get("block_stories", {}) or key in self.store.data.get(
                "story_attempts", {}
            ):
                continue
            self.store.data.setdefault("story_attempts", {})[key] = self.engine.now().isoformat()
            await self.store.commit()
            try:
                await self.generate_block_story(block)
            except Exception:
                self.ctx.logger.warning("阶段故事未生成，保留原日程；可在面板手动重试")
