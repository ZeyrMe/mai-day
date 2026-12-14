"""Deterministic daily plans plus append-only events; no Host imports or model dependencies."""

from __future__ import annotations

import hashlib
import random
import uuid
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .config_models import Block, Config, Week, presets
from .runtime import StateFile, render


def parse(value):
    return datetime.fromisoformat(value)


def format_anchor(template: str, title: str, intent: str, status: str, limit: int) -> str:
    """Format the anchor text within limit while preserving status and closing parentheses."""
    if limit <= 0:
        return ""
    clean_title = str(title or "").strip()
    clean_intent = str(intent or "").strip()
    clean_status = str(status or "")
    title_budget = max(0, limit - len(clean_status))
    if clean_intent:
        full = f"{clean_title}（{clean_intent}）"
        if len(full) <= title_budget:
            fitted = full
        elif title_budget >= len(clean_title) + 3:
            fitted = f"{clean_title}（{clean_intent[: title_budget - len(clean_title) - 2]}）"
        else:
            fitted = clean_title[:title_budget]
    else:
        fitted = clean_title[:title_budget]
    return render(template, title=fitted, status=clean_status)[:limit]


_EVENT_LABELS = {
    "wake": "刚睡醒",
    "sleep": "准备睡了",
    "block_end": "刚结束上一件事",
    "sleep_deferred": "聊得正热顺延入睡",
    "sleep_compensated": "昨晚晚睡补眠",
    "sleep_overlay_repaired": "修复异常延睡记录",
    "manual_added": "新增临时安排",
    "calendar_updated": "同步日历约定",
    "future_plan_refreshed": "重排了后续软安排",
    "shared": "在群里分享了新鲜事",
    "admin_wake": "被管理员临时唤醒",
    "self_note": "随手记下近况",
    "external": "刚发生的事",
}


class Engine:
    def __init__(self, config: Config, store: StateFile):
        self.config, self.store = config, store
        self.zone = ZoneInfo(config.timezone)
        self.invalidate_schedule()

    def invalidate_schedule(self):
        self._schedule_cache = None

    def runtime_overrides(self) -> dict:
        raw = self.store.data.get("runtime_overrides")
        return raw if isinstance(raw, dict) else {}

    def active_preset(self) -> str:
        preset = str(self.runtime_overrides().get("preset") or "").strip()
        defaults = {p.name: p for p in presets()}
        if preset and (preset in self.config.preset_map or preset in defaults):
            return preset
        return self.config.preset

    def active_week(self) -> Week:
        custom = self.runtime_overrides().get("week_template")
        if isinstance(custom, dict) and (custom.get("weekdays") or custom.get("weekend")):
            return Week.model_validate(custom)
        name = self.active_preset()
        defaults = {p.name: p for p in presets()}
        return self.config.preset_map.get(name) or defaults[name]

    def is_group_observed(self, platform: str, group_id: str) -> bool:
        if not group_id:
            return False
        overrides = self.runtime_overrides().get("observation_overrides")
        if isinstance(overrides, dict):
            key = f"{platform}:{group_id}"
            if key in overrides:
                return bool(overrides[key])
        return any(
            target.platform == platform and target.group_id == group_id
            for target in self.config.passive_observation_groups
        )

    def now(self):
        return datetime.now(self.zone)

    def calendar_date(self, now):
        return now.astimezone(self.zone).date()

    def wall(self, day: date, hhmm: str):
        return datetime.combine(day, time.fromisoformat(hhmm), self.zone)

    def hard_bedtime(self, start):
        start = start.astimezone(self.zone)
        value = self.wall(start.date(), self.config.hard_bedtime)
        if value < start and start.hour >= 12 and value.hour < 12:
            value += timedelta(days=1)
        return value

    def event(self, kind, detail, now, *, source="day", event_id="", **fields):
        key = event_id or uuid.uuid4().hex
        for item in self.store.data["events"]:
            if item["id"] == key:
                return item
        row = {
            "id": key,
            "at": now.isoformat(),
            "calendar_date": self.calendar_date(now).isoformat(),
            "kind": kind,
            "text": render(self.config.event_template, kind=_EVENT_LABELS.get(kind, kind), detail=detail),
            "source": source,
            **fields,
        }
        self.store.data["event_revision"] = self.event_revision + 1
        self.store.data["events"].append(row)
        self.store.mark_dirty()
        return row

    @property
    def event_revision(self):
        return self.store.data.get("event_revision", len(self.store.data["events"]))

    def prune_routes(self, now):
        routes = self.store.data["routes"]
        cutoff = now - timedelta(days=max(3, self.config.window_days))
        for route in routes.values():
            route.setdefault("seen_at", route.get("human_at") or now.isoformat())
        recent = sorted(routes.items(), key=lambda item: parse(item[1]["seen_at"]))
        self.store.data["routes"] = {
            stream: route
            for stream, route in recent[-self.config.scope.max_tracked_streams :]
            if parse(route["seen_at"]) >= cutoff
        }
        self.store.mark_dirty()

    def prune_history(self, now):
        data = self.store.data
        day = self.calendar_date(now)
        if data.get("history_pruned_on") == day.isoformat():
            if len(data["routes"]) > self.config.scope.max_tracked_streams:
                self.prune_routes(now)
            return
        cutoff = now - timedelta(days=max(3, self.config.window_days))
        data["event_revision"] = self.event_revision
        data["events"] = [row for row in data["events"] if parse(row["at"]) >= cutoff]
        data["manual"] = [row for row in data["manual"] if parse(row["end"]) >= cutoff]
        day_cutoff = self.calendar_date(cutoff).isoformat()
        for key in ("plans", "future_revisions", "greetings"):
            if key in data:
                data[key] = {stamp: row for stamp, row in data[key].items() if stamp[:10] >= day_cutoff}
        for key in ("catchup_done", "catchup_retries"):
            data[key] = {
                identifier: row
                for identifier, row in data.get(key, {}).items()
                if (row.get("at") and parse(row["at"]) >= cutoff)
                or (
                    data.get("catchup_pending")
                    and identifier.endswith(":" + data.get("sleep_started_at", ""))
                )
            }
        data["shared_at"] = {key: stamp for key, stamp in data["shared_at"].items() if parse(stamp) >= cutoff}
        self.prune_routes(now)
        live_blocks = {row["id"] for row in data["manual"]}
        for key in ("plans", "future_revisions"):
            live_blocks.update(row["id"] for plan in data.get(key, {}).values() for row in plan["blocks"])
        data["block_stories"] = {
            key: row
            for key, row in data.get("block_stories", {}).items()
            if row.get("end", "")[:10] >= day_cutoff
        }
        data["story_attempts"] = {
            key: stamp for key, stamp in data.get("story_attempts", {}).items() if stamp[:10] >= day_cutoff
        }
        data["overlays"] = {
            key: row
            for key, row in data["overlays"].items()
            if key in live_blocks or (row.get("start") and parse(row["start"]) >= cutoff)
        }
        data["leases"] = {
            key: row for key, row in data["leases"].items() if parse(row["expires_at"]) >= cutoff
        }
        for key, row in list(data["settlements"].items()):
            # Legacy receipts get one full retention window after upgrading.
            if parse(row.setdefault("at", now.isoformat())) < cutoff:
                del data["settlements"][key]
        data["history_pruned_on"] = day.isoformat()
        self.invalidate_schedule()
        self.store.mark_dirty()

    def block_row(self, day, block, key):
        start, end = self.wall(day, block.start), self.wall(day, block.end)
        if end <= start:
            end += timedelta(days=1)
        return {
            "id": key,
            "source_id": key,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "title": block.title,
            "flexibility": block.flexibility,
            "sleeping": block.sleeping,
            "max_shift_minutes": block.max_shift_minutes,
            "negotiable": block.negotiable and block.flexibility != "locked",
            "reply_weight": block.reply_weight,
        }

    def plan(self, day: date, context=None, todos=None):
        key = day.isoformat()
        data = self.store.data
        if key in data["plans"]:
            return data["plans"][key]
        plan = self.draft(day, context, todos)
        data["plans"][key] = plan
        self.invalidate_schedule()
        self.store.save()
        return plan

    def draft(self, day, context=None, todos=None, *, salt=""):
        key = day.isoformat()
        data = self.store.data
        preset_name = self.active_preset()
        week = self.active_week()
        weekend = (context or {}).get("is_workday") is False
        if (context or {}).get("is_workday") is None:
            weekend = day.weekday() >= 5
        skeleton = week.override_map.get(str(day.isoweekday()), week.weekend if weekend else week.weekdays)
        rows = [self.block_row(day, block, f"{key}:{i}") for i, block in enumerate(skeleton)]
        rows += [
            self.block_row(day, extra.block, f"{key}:extra:{i}")
            for i, extra in enumerate(self.config.extras)
            if not extra.date or extra.date == key
        ]
        for todo in todos or []:
            if todo.get("ownership") not in ("self", "mutual"):
                continue
            try:
                start, end = parse(todo["start"]), parse(todo["end"])
                if start.tzinfo is None or end.tzinfo is None or end <= start:
                    continue
                rows.append(
                    {
                        "id": f"todo:{todo['id']}",
                        "start": start.isoformat(),
                        "end": end.isoformat(),
                        "title": str(todo.get("text", "有安排")),
                        "stream_id": str(todo.get("stream_id", "")),
                        "flexibility": "locked"
                        if todo.get("ownership") == "mutual"
                        else todo.get("flexibility", "soft"),
                        "sleeping": False,
                    }
                )
            except (KeyError, ValueError, TypeError):
                continue
        settings = self.config.volatility[self.config.volatility_level]
        seed = int.from_bytes(hashlib.sha256((key + salt).encode()).digest()[:8], "big")
        rng = random.Random(seed)
        locked = [row for row in rows if row["flexibility"] == "locked"]
        conflicts = []
        for index, row in enumerate(locked):
            for other in locked[index + 1 :]:
                if parse(row["start"]) < parse(other["end"]) and parse(other["start"]) < parse(row["end"]):
                    conflicts.append([row["id"], other["id"]])
        changes = []
        # Keep outer endpoints fixed so independently generated neighbouring days also meet.
        # A shared boundary moves once for both blocks; locked anchors and explicit zero stay fixed.
        originals = {row["id"]: (parse(row["start"]), parse(row["end"])) for row in rows}
        ordered = sorted(rows, key=lambda row: row["start"])
        for left, right in zip(ordered, ordered[1:]):
            boundary = parse(left["end"])
            if boundary != parse(right["start"]) or "locked" in (left["flexibility"], right["flexibility"]):
                continue

            def shift_limit(row):
                value = row.get("max_shift_minutes")
                return settings.jitter_minutes if value is None or value < 0 else value

            jitter = min(shift_limit(left), shift_limit(right))
            lower = max(boundary - timedelta(minutes=jitter), parse(left["start"]) + timedelta(minutes=30))
            upper = min(boundary + timedelta(minutes=jitter), parse(right["end"]) - timedelta(minutes=30))
            if right["sleeping"]:
                upper = min(upper, self.hard_bedtime(boundary))
                lower = min(lower, upper)
                lower = max(lower, parse(left["start"]) + timedelta(minutes=30))
            # Calendar/extras may overlap the skeleton. Never move across their locked boundaries.
            for anchor in locked:
                a, b = parse(anchor["start"]), parse(anchor["end"])
                if boundary <= a:
                    upper = min(upper, a)
                elif boundary >= b:
                    lower = max(lower, b)
                else:
                    lower = upper = boundary
            if lower > upper:
                continue
            low = int((lower - boundary).total_seconds() / 60)
            high = int((upper - boundary).total_seconds() / 60)
            moved = boundary + timedelta(minutes=rng.randint(low, high))
            left["end"] = right["start"] = moved.isoformat()
        for row in rows:
            start, end = parse(row["start"]), parse(row["end"])
            before_start, before_end = originals[row["id"]]
            if (start, end) != (before_start, before_end):
                changes.append(
                    {
                        "block_id": row["id"],
                        "jitter_minutes": int((start - before_start).total_seconds() / 60),
                        "end_jitter_minutes": int((end - before_end).total_seconds() / 60),
                    }
                )
            if (
                row["flexibility"] == "open"
                and not row["sleeping"]
                and row.get("source_id", row["id"]) == row["id"]
                and end - start >= timedelta(minutes=90)
                and self.config.micro_events
                and rng.random() < settings.micro_probability
            ):
                changes.append(
                    {
                        "block_id": row["id"],
                        "original_title": row["title"],
                        "title": rng.choice(self.config.micro_events),
                        "duration_minutes": self.config.micro_duration_minutes,
                    }
                )
        nap = self.config.nap
        if (
            nap.enabled
            and (not nap.debt_only or data["sleep_debt_minutes"] > 0)
            and rng.random() < nap.probability
        ):
            start, finish = self.wall(day, nap.start), self.wall(day, nap.end)
            end = min(finish, start + timedelta(minutes=nap.duration_minutes))
            if end > start and not any(
                start < parse(row["end"]) and parse(row["start"]) < end for row in locked
            ):
                rows.append(
                    {
                        "id": f"{key}:nap",
                        "start": start.isoformat(),
                        "end": end.isoformat(),
                        "title": nap.title,
                        "flexibility": "soft",
                        "sleeping": True,
                        "negotiable": True,
                    }
                )
        return {
            "calendar_date": key,
            "generated_at": self.now().isoformat(),
            "preset": preset_name,
            "volatility_level": self.config.volatility_level,
            "blocks": sorted(rows, key=lambda row: row["start"]),
            "sampled_changes": changes,
            "conflicts": conflicts,
            "calendar": context or {},
        }

    def _schedule_blocks(self, now, until=None, contexts=None, appointments=None):
        """Collect source rows before overlays and overlap projection change their times."""
        day = self.calendar_date(now)
        rows = []
        max_offset = max(1, (self.calendar_date(until) - day).days) if until else 1
        plans = []
        for offset in range(-1, max_offset + 1):
            target = day + timedelta(days=offset)
            plan = self.store.data["plans"].get(target.isoformat()) or self.draft(
                target, (contexts or {}).get(target.isoformat())
            )
            plans.append(plan)
            rows.extend({**row} for row in plan["blocks"])
        rows.extend(
            dict(row) for row in self.store.data["manual"] if parse(row["end"]) > now - timedelta(days=3)
        )
        revisions = self.store.data.get("future_revisions", {})
        for offset in range(-1, max_offset + 1):
            revision = revisions.get((day + timedelta(days=offset)).isoformat())
            if revision:
                suppressed = set(revision["suppressed"])
                rows = [row for row in rows if row["id"] not in suppressed]
                rows.extend(dict(row) for row in revision["blocks"])
                plans.append(revision)
        indexed = {row["id"]: row for row in rows}
        for plan in plans:
            for change in plan.get("sampled_changes", []):
                if "duration_minutes" not in change:
                    continue
                original = indexed.get(change["block_id"])
                if original:
                    deviation = dict(original)
                    deviation["id"] += ":micro"
                    deviation["title"] = change["title"]
                    deviation["end"] = min(
                        parse(original["end"]),
                        parse(original["start"]) + timedelta(minutes=change["duration_minutes"]),
                    ).isoformat()
                    deviation["manual"] = True
                    deviation["sleeping"] = False
                    rows.append(deviation)
        # Calendar revisions are projected separately; original daily plans remain immutable.
        if appointments is None and "calendar_todos" in self.store.data:
            appointments = self.store.data["calendar_todos"].values()
        if appointments is not None:
            rows = [row for row in rows if not row["id"].startswith("todo:")]
            rows.extend(dict(row) for row in appointments if parse(row["end"]) > now - timedelta(days=3))
        return rows

    def effective_blocks(self, now, until=None, contexts=None):
        if until is not None or contexts is not None:
            return self._project_blocks(now, until, contexts)
        key = (self.calendar_date(now), self.event_revision, self.store.data["sleep_debt_minutes"])
        if self._schedule_cache is None or self._schedule_cache[0] != key:
            self._schedule_cache = (key, self._project_blocks(now))
        return [dict(row) for row in self._schedule_cache[1]]

    def _project_blocks(self, now, until=None, contexts=None, appointments=None):
        rows = self._schedule_blocks(now, until, contexts, appointments)
        # Delays and compensation are overlays, never mutations of the original plan.
        for row in rows:
            overlay = self.store.data["overlays"].get(row["id"], {})
            row.update(overlay)
        # Produce a non-overlapping projection; immutable source plans remain available separately.
        # Higher-priority locked appointments and explicit additions take time from soft/open slots.
        ordered = sorted(
            rows,
            key=lambda row: (
                row["flexibility"] == "locked",
                row.get("manual", False),
                row["sleeping"],
                row["flexibility"] == "soft",
                row["start"],
            ),
            reverse=True,
        )
        projected, occupied = [], []
        for row in ordered:
            segments = [(parse(row["start"]), parse(row["end"]))]
            for left, right in occupied:
                remaining = []
                for start, end in segments:
                    if right <= start or left >= end:
                        remaining.append((start, end))
                    else:
                        if start < left:
                            remaining.append((start, left))
                        if right < end:
                            remaining.append((right, end))
                segments = remaining
            for start, end in segments:
                if end > start:
                    projected.append({**row, "start": start.isoformat(), "end": end.isoformat()})
                    occupied.append((start, end))
        return sorted(projected, key=lambda row: row["start"])

    def state(self, now=None):
        now = (now or self.now()).astimezone(self.zone)
        if not self.config.enabled:
            return {
                "now": now.isoformat(),
                "calendar_date": now.date().isoformat(),
                "sleeping": False,
                "phase": "disabled",
                "current_block": None,
                "anchor": "",
                "revision": self.event_revision,
            }
        rows = self.effective_blocks(now)
        active = [row for row in rows if parse(row["start"]) <= now < parse(row["end"])]
        # Real appointments and manual extras take precedence; soft overlaps never override anchors.
        active.sort(
            key=lambda row: (
                row["flexibility"] == "locked",
                row.get("manual", False),
                row["sleeping"],
                row["flexibility"] == "soft",
                row["start"],
            ),
            reverse=True,
        )
        current = (
            active[0]
            if active
            else {"id": "open", "title": self.config.open_title, "flexibility": "open", "sleeping": False}
        )
        # Reconcile completed main sleeps before checking the awake limit. This is
        # deliberately derived in read-only queries too: a missed tick/restart
        # must not turn last night's sleep into another day of continuous wake.
        awake_since = parse(self.store.data.get("awake_since") or now.isoformat())
        completed_sleep = None
        for row in rows:
            if row["sleeping"] and not row.get("source_id", row["id"]).endswith(":nap"):
                end = parse(row["end"])
                if awake_since < end <= now:
                    awake_since, completed_sleep = end, row
        forced_rest = self.store.data.get("forced_rest") or {}
        if forced_rest and parse(forced_rest["end"]) <= now:
            awake_since = max(awake_since, parse(forced_rest["end"]))
        forced_sleep = bool(forced_rest and parse(forced_rest["end"]) > now)
        if completed_sleep and forced_sleep:
            rested = now - parse(completed_sleep["start"])
            if rested >= timedelta(hours=self.config.forced_rest_hours):
                forced_sleep = False
                forced_rest = None
        planned_sleep = bool(current["sleeping"])
        if not forced_sleep and not current["sleeping"] and current["flexibility"] != "locked":
            forced_sleep = now - awake_since >= timedelta(hours=self.config.max_awake_hours)
            if forced_sleep:
                forced_rest = {
                    "start": now.isoformat(),
                    "end": (now + timedelta(hours=self.config.forced_rest_hours)).isoformat(),
                }
        wake_until = parse(self.store.data.get("wake_until") or now.isoformat())
        sleeping = (planned_sleep or forced_sleep) and not wake_until > now
        status = ""
        cfg = self.config.low_energy
        clock = now.strftime("%H:%M")
        in_window = (
            cfg.start <= clock < cfg.end if cfg.start <= cfg.end else clock >= cfg.start or clock < cfg.end
        )
        low_energy = bool(cfg.enabled and in_window and not sleeping)
        hint_key, hint_max_turns, hint_minutes = "", 0, 0
        if sleeping:
            status = self.config.sleep_hint
        elif self.config.good_morning_mode == "passive_hint" and now - awake_since <= timedelta(
            minutes=self.config.greeting_window_minutes
        ):
            status = self.config.waking_hint
        else:
            impending = [
                row
                for row in rows
                if row["sleeping"]
                and now < parse(row["start"]) <= now + timedelta(minutes=self.config.greeting_window_minutes)
            ]
            if impending and self.config.good_night_mode == "passive_hint":
                night = min(impending, key=lambda row: row["start"])
                status = self.config.sleepy_hint
                hint_key = "sleepy:" + night.get("source_id", night["id"])
                hint_max_turns, hint_minutes = 2, 15
            elif low_energy:
                status = cfg.hint
                window_day = now.date() - timedelta(days=int(cfg.start > cfg.end and clock < cfg.end))
                hint_key = f"low_energy:{window_day}:{cfg.start}"
                hint_max_turns = cfg.hint_max_turns
        return {
            "now": now.isoformat(),
            "calendar_date": now.date().isoformat(),
            "sleeping": sleeping,
            "sleep_reason": "planned" if current["sleeping"] else "forced" if sleeping else "",
            "awake_since": awake_since.isoformat(),
            "completed_sleep": completed_sleep,
            "forced_rest": forced_rest if forced_sleep else None,
            "low_energy": low_energy,
            "status": status,
            "hint_key": hint_key,
            "hint_max_turns": hint_max_turns,
            "hint_minutes": hint_minutes,
            "phase": "sleep" if sleeping else "awake",
            "current_block": current,
            "anchor": format_anchor(
                self.config.anchor_template,
                current["title"],
                current.get("intent", ""),
                status,
                self.config.hint_chars,
            ),
            "revision": self.event_revision,
            "sleep_debt_minutes": self.store.data["sleep_debt_minutes"],
            "negotiable": current.get("negotiable", current["flexibility"] != "locked"),
        }

    def transition(self, now=None):
        now = now or self.now()
        state = self.state(now)
        previous = self.store.data.get("last_state")
        if not self.config.enabled:
            return state, previous
        self.store.data["awake_since"] = state["awake_since"]
        self.store.data["forced_rest"] = state["forced_rest"]
        if previous and previous["sleeping"] and not state["sleeping"]:
            completed = state.get("completed_sleep") or {}
            # A temporary override is not a completed rest and must not erase
            # the wake limit or create a fictitious full night's recovery.
            if parse(self.store.data.get("wake_until") or now.isoformat()) <= now:
                self.store.data["awake_since"] = state["awake_since"]
            state = self.state(now)
            if str(previous.get("block_id", "")).endswith(":nap"):
                self.store.data["sleep_debt_minutes"] = max(
                    0, self.store.data["sleep_debt_minutes"] - self.config.nap.duration_minutes
                )
            overlay = self.store.data["overlays"].get(
                completed.get("source_id", completed.get("id", "")) or previous.get("block_id"), {}
            )
            compensation = overlay.get("compensation_minutes", 0)
            if compensation and not overlay.get("compensated"):
                self.store.data["sleep_debt_minutes"] = max(
                    0, self.store.data["sleep_debt_minutes"] - compensation
                )
                overlay["compensated"] = True
                self.event("sleep_compensated", f"多睡了 {int(round(compensation))} 分钟补觉", now)
            self.event("wake", "醒了", now, event_id=f"wake:{now.isoformat()}")
        elif previous and not previous["sleeping"] and state["sleeping"]:
            self.event("sleep", "休息了", now, event_id=f"sleep:{now.isoformat()}")
        previous_id = previous.get("block_id") if previous else None
        changed = previous_id and previous_id != state["current_block"]["id"]
        ended = changed and any(
            item["kind"] == "block_end"
            and (
                item["id"] == f"end:{previous_id}"
                or (
                    item["id"].startswith(f"end:{previous_id}:")
                    and item.get("block", {}).get("id") in (None, previous_id)
                )
            )
            for item in self.store.data["events"]
        )
        if changed and not ended:
            self.event(
                "block_end",
                previous.get("title", ""),
                now,
                event_id=f"end:{previous_id}",
                block=previous.get("block", {}),
            )
        self.store.data["last_state"] = {
            "sleeping": state["sleeping"],
            "block_id": state["current_block"]["id"],
            "title": state["current_block"]["title"],
            "start": state["current_block"].get("start", ""),
            "block": dict(state["current_block"]),
        }
        self.store.mark_dirty()
        return state, previous

    def _sleep_bounds(self, original, rows, compensation):
        """All limits belong to the immutable source night, including after midnight."""
        start, end = parse(original["start"]), parse(original["end"])
        deadline = min(self.hard_bedtime(start), end)
        compensated_end = end + timedelta(minutes=compensation)
        for anchor in rows:
            if anchor["flexibility"] != "locked":
                continue
            left, right = parse(anchor["start"]), parse(anchor["end"])
            if start <= left:
                deadline = min(deadline, left)
            if right > end:
                compensated_end = min(compensated_end, max(end, left))
        return deadline, compensated_end

    def repair_sleep_overlays(self, now=None):
        """Bound persisted legacy deferrals; preserve the old values in an audit event."""
        data = self.store.data
        rows = [row for plan in data["plans"].values() for row in plan["blocks"]]
        rows += [row for plan in data.get("future_revisions", {}).values() for row in plan["blocks"]]
        rows += data["manual"]
        if data.get("calendar_todos") is not None:
            rows = [row for row in rows if not row["id"].startswith("todo:")]
            rows += list(data["calendar_todos"].values())
        indexed = {row["id"]: row for row in rows}
        repaired = []
        for key, overlay in data["overlays"].items():
            original = indexed.get(key)
            if not original or not original["sleeping"] or original["flexibility"] == "locked":
                continue
            before = dict(overlay)
            compensation = min(
                self.config.compensation_minutes, max(0, overlay.get("compensation_minutes", 0))
            )
            deadline, end = self._sleep_bounds(original, rows, compensation)
            if "start" in overlay:
                # A source block may itself begin after the configured hard bedtime.
                deadline = max(parse(original["start"]), deadline)
                overlay["start"] = min(parse(overlay["start"]), deadline).isoformat()
            if "end" in overlay:
                end = max(parse(original["end"]), min(parse(overlay["end"]), end))
                overlay["end"] = end.isoformat()
                overlay["compensation_minutes"] = max(0, (end - parse(original["end"])).total_seconds() / 60)
            if overlay != before:
                repaired.append(key)
                self.event(
                    "sleep_overlay_repaired",
                    f"已将「{original['title']}」的延睡与补觉收窄到源计划允许的范围",
                    now or self.now(),
                    block_id=key,
                    original_overlay=before,
                    repaired_overlay=dict(overlay),
                )
        return repaired

    def defer_sleep(self, now, multiplier=1):
        settings = self.config.volatility[self.config.volatility_level]
        if not settings.delay_sleep or self.state(now)["sleeping"]:
            return False
        rows = self.effective_blocks(now)
        candidates = [
            row
            for row in rows
            if row["sleeping"]
            and row["flexibility"] != "locked"
            and now - timedelta(minutes=self.config.delay_minutes)
            <= parse(row["start"])
            <= now + timedelta(minutes=self.config.delay_minutes)
        ]
        if not candidates:
            return False
        row = min(candidates, key=lambda row: row["start"])
        sources = self._schedule_blocks(now)
        original = next(source for source in sources if source["id"] == row["id"])
        hard, _ = self._sleep_bounds(original, sources, 0)
        until = min(now + timedelta(minutes=self.config.delay_minutes * multiplier), hard)
        # Minute precision prevents every message from adding seconds of debt and event noise.
        until = until.replace(second=0, microsecond=0)
        if until <= parse(row["start"]):
            return False
        shift = (until - parse(row["start"])).total_seconds() / 60
        overlay = self.store.data["overlays"].setdefault(row["id"], {})
        overlay["start"] = until.isoformat()
        if settings.sleep_debt:
            self.store.data["sleep_debt_minutes"] = min(
                self.config.max_debt_minutes, self.store.data["sleep_debt_minutes"] + shift
            )
            _, compensated_end = self._sleep_bounds(
                original,
                sources,
                min(self.config.compensation_minutes, self.store.data["sleep_debt_minutes"]),
            )
            overlay["end"] = compensated_end.isoformat()
            overlay["compensation_minutes"] = max(
                0, (compensated_end - parse(original["end"])).total_seconds() / 60
            )
        self.event(
            "sleep_deferred",
            f"原定 {parse(original['start']).astimezone(self.zone).strftime('%H:%M')} 入睡，顺延到 {until.astimezone(self.zone).strftime('%H:%M')}",
            now,
            event_id=f"delay:{row['id']}:{until.isoformat()}",
            block_id=row["id"],
            original_start=original["start"],
            effective_start=until.isoformat(),
        )
        return True

    def sync_calendar(self, todos, now):
        projected = {}
        for todo in todos:
            if todo.get("ownership") not in ("self", "mutual"):
                continue
            try:
                start, end = parse(todo["start"]), parse(todo["end"])
                if start.tzinfo is None or end.tzinfo is None or end <= start:
                    continue
                key = f"todo:{todo['id']}"
                projected[key] = {
                    "id": key,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "title": str(todo.get("text", "有安排")),
                    "stream_id": str(todo.get("stream_id", "")),
                    "sleeping": False,
                    "flexibility": "locked"
                    if todo["ownership"] == "mutual"
                    else todo.get("flexibility", "soft"),
                    "revision": todo.get("revision", 1),
                }
            except (KeyError, ValueError, TypeError):
                continue
        if self.store.data.get("calendar_todos") != projected:
            self.store.data["calendar_todos"] = projected
            self.event("calendar_updated", f"更新了 {len(projected)} 条今日约定安排", now)

    def add_manual(self, block: Block, now, day=None):
        row = self.block_row(day or self.calendar_date(now), block, f"manual:{uuid.uuid4().hex}")
        if parse(row["end"]) <= now:
            raise ValueError("日程结束时间已经过去")
        for other in self.effective_blocks(now):
            if (
                other["flexibility"] == "locked"
                and parse(row["start"]) < parse(other["end"])
                and parse(other["start"]) < parse(row["end"])
            ):
                raise ValueError(f"与刚性日程冲突：{other['title']}")
        row["manual"] = True
        self.store.data["manual"].append(row)
        self.event("manual_added", row["title"], now, event_id=row["id"], block=row)
        return row

    def replan_future(self, day, now):
        original = self.plan(day)
        revisions = self.store.data.setdefault("future_revisions", {})
        previous = revisions.get(day.isoformat(), {})
        started = [row for row in previous.get("blocks", []) if parse(row["start"]) <= now]
        started_ids = {row["id"] for row in started}
        started_sources = {row.get("source_id", row["id"]) for row in started}
        already_suppressed = set(previous.get("suppressed", []))
        started_sources.update(
            row.get("source_id", row["id"])
            for row in original["blocks"]
            if row["id"] not in already_suppressed and parse(row["start"]) <= now
        )
        revision_id = uuid.uuid4().hex
        revised = self.draft(day, original.get("calendar"), salt=revision_id)
        future = [
            {**row, "source_id": row.get("source_id", row["id"]), "id": f"revision:{revision_id}:{row['id']}"}
            for row in revised["blocks"]
            if parse(row["start"]) > now
            and row["flexibility"] != "locked"
            and row.get("source_id", row["id"]) not in started_sources
        ]
        suppressed = {
            row["id"]
            for row in original["blocks"]
            if parse(row["start"]) > now
            and row["flexibility"] != "locked"
            and not row["id"].startswith("todo:")
            and row.get("source_id", row["id"]) not in started_sources
        }
        future_ids = {row["id"] for row in future}
        revisions[day.isoformat()] = {
            "blocks": [*started, *future],
            "suppressed": sorted(suppressed | already_suppressed),
            "sampled_changes": [
                *(
                    change
                    for change in previous.get("sampled_changes", [])
                    if change["block_id"] in started_ids
                ),
                *(
                    {**change, "block_id": f"revision:{revision_id}:{change['block_id']}"}
                    for change in revised["sampled_changes"]
                    if f"revision:{revision_id}:{change['block_id']}" in future_ids
                ),
            ],
        }
        self.event(
            "future_plan_refreshed", f"已重排 {day.isoformat()} 剩余的柔性空闲时段", now, revision=revision_id
        )
        return future

    def availability_window(self, start, end, now):
        left = parse(start)
        right = parse(end) if end else left + timedelta(hours=1)
        if left.tzinfo is None or right.tzinfo is None or right <= left:
            raise ValueError("需要有时区且结束晚于开始的时段")
        if (
            left < now - timedelta(seconds=2)
            or right <= now
            or left.astimezone(self.zone).date() > now.date() + timedelta(days=365)
            or right - left > timedelta(days=7)
        ):
            raise ValueError("检查未来365天内开始、长度不超过7天的时段")
        return left, right

    def availability(self, start, end, contexts=None, appointments=None, *, now=None):
        now = now or self.now()
        left, right = self.availability_window(start, end, now)
        if right > now + timedelta(days=7):
            contexts = contexts or {}
            week = self.active_week()
            rows = []
            for offset in range(
                -1, (right.astimezone(self.zone).date() - left.astimezone(self.zone).date()).days + 1
            ):
                day = left.astimezone(self.zone).date() + timedelta(days=offset)
                context = contexts.get(day.isoformat(), {})
                weekend = not context.get("is_workday", day.weekday() < 5)
                blocks = week.override_map.get(
                    str(day.isoweekday()), week.weekend if weekend else week.weekdays
                )
                rows.extend(
                    self.block_row(day, block, f"forecast:{day}:{i}") for i, block in enumerate(blocks)
                )
                rows.extend(
                    self.block_row(day, extra.block, f"forecast:{day}:extra:{i}")
                    for i, extra in enumerate(self.config.extras)
                    if not extra.date or extra.date == day.isoformat()
                )
            if appointments is None:
                appointments = self.store.data.get("calendar_todos", {}).values()
            confirmed = [*self.store.data["manual"], *appointments]
            hits = [row for row in confirmed if left < parse(row["end"]) and parse(row["start"]) < right]
            hard = [
                row for row in hits if row.get("flexibility") == "locked" or not row.get("negotiable", True)
            ]
            predicted = [row for row in rows if left < parse(row["end"]) and parse(row["start"]) < right]
            valid = all(
                contexts.get((left.astimezone(self.zone).date() + timedelta(days=i)).isoformat(), {}).get(
                    "valid", False
                )
                for i in range(
                    (right.astimezone(self.zone).date() - left.astimezone(self.zone).date()).days + 1
                )
            )
            status = (
                "conflict_locked"
                if hard
                else "uncertain"
                if not valid
                else "likely_busy"
                if hits or any(row["sleeping"] or row["flexibility"] != "open" for row in predicted)
                else "likely_free"
                if predicted
                else "uncertain"
            )
            return {
                "availability": status,
                "horizon": "far",
                "conflicts": hard or hits,
                "predicted_blocks": predicted,
                "free_windows": [],
                "basis": "已确认的约定冲突"
                if hard
                else "按目标日休班与周模板推断，尚未生成实际日程"
                if valid
                else "目标日调休资料不可验证，仅供参考",
            }
        rows = self._project_blocks(now, right, contexts, appointments)
        conflicts = [row for row in rows if left < parse(row["end"]) and parse(row["start"]) < right]
        hard = [row for row in conflicts if row["flexibility"] == "locked" or not row.get("negotiable", True)]
        status = (
            "conflict_locked"
            if hard
            else "negotiable"
            if any(row["flexibility"] == "soft" for row in conflicts)
            else "free"
        )
        free = [
            {
                "start": max(left, parse(row["start"])).isoformat(),
                "end": min(right, parse(row["end"])).isoformat(),
            }
            for row in rows
            if row["flexibility"] == "open" and left < parse(row["end"]) and parse(row["start"]) < right
        ]
        return {"availability": status, "horizon": "near", "conflicts": conflicts, "free_windows": free}

    def free(self, stream_id, now=None, *, ignore_lease=False):
        now = now or self.now()
        if not stream_id:
            return False, "missing_stream"
        state = self.state(now)
        route = self.store.data["routes"].get(stream_id, {})
        observed = self.is_group_observed(str(route.get("platform") or ""), str(route.get("group_id") or ""))
        if observed:
            return False, "observation_only"
        if not self.config.enabled:
            return True, "disabled"
        if state["sleeping"] or state["current_block"]["flexibility"] != "open":
            return False, "busy"
        last = self.store.data["shared_at"].get(stream_id)
        if last and now < parse(last) + timedelta(minutes=self.config.share_cooldown_minutes):
            return False, "cooldown"
        if not ignore_lease and any(
            lease["stream_id"] == stream_id and parse(lease["expires_at"]) > now
            for lease in self.store.data["leases"].values()
        ):
            return False, "reserved"
        return True, "open"

    def reserve(self, stream_id, now=None, *, purpose="share"):
        now = now or self.now()
        allowed, reason = self.free(stream_id, now)
        if purpose == "share" and not allowed:
            return {"value": False, "reason": reason}
        key = uuid.uuid4().hex
        lease = {
            "id": key,
            "stream_id": stream_id,
            "purpose": purpose,
            "expires_at": (now + timedelta(seconds=self.config.share_lease_seconds)).isoformat(),
        }
        self.store.data["leases"][key] = lease
        self.store.save()
        return {"value": True, "lease": lease}

    def settle(self, lease_id, sent, receipt_id, now=None):
        now = now or self.now()
        if not isinstance(sent, bool):
            raise ValueError("sent 必须是布尔值")
        if lease_id in self.store.data["settlements"]:
            return self.store.data["settlements"][lease_id]
        if sent and not receipt_id:
            raise ValueError("成功结算必须有回执标识")
        lease = self.store.data["leases"].pop(lease_id, None)
        if lease is None:
            raise ValueError("租约不存在")
        # A valid send may finish shortly after the lease expires: actual receipt is the source of truth.
        row = {"sent": bool(sent), "receipt_id": receipt_id, "lease_id": lease_id, "at": now.isoformat()}
        self.store.data["settlements"][lease_id] = row
        if sent:
            self.store.data["shared_at"][lease["stream_id"]] = now.isoformat()
            purpose_label = "见闻搬运" if lease["purpose"] == "share" else lease["purpose"]
            self.event(
                "shared",
                purpose_label,
                now,
                event_id=f"{lease['stream_id']}:receipt:{receipt_id}",
                source=lease["purpose"],
            )
        self.store.save()
        return row


def initial_state():
    return {
        "schema_version": 1,
        "plans": {},
        "events": [],
        "manual": [],
        "overlays": {},
        "routes": {},
        "sleep_debt_minutes": 0,
        "awake_since": "",
        "wake_until": "",
        "last_state": None,
        "leases": {},
        "settlements": {},
        "shared_at": {},
        "greetings": {},
        "block_stories": {},
        "story_attempts": {},
    }
