from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from test_narrative import make


def test_far_holiday_uses_rest_template_without_persisting_plan(tmp_path):
    p = make(tmp_path)
    day = p.engine.now().date() + timedelta(days=30)
    week = p.config.preset_map[p.config.preset]
    week.weekdays = [type(week.weekdays[0])(start="09:00", end="18:00", title="上班", flexibility="locked")]
    week.weekend = [type(week.weekdays[0])(start="09:00", end="18:00", title="休息", flexibility="open")]
    start, end = f"{day}T10:00:00+08:00", f"{day}T11:00:00+08:00"
    assert p.engine.availability(start, end)["availability"] == "uncertain"
    contexts = {str(day): {"is_workday": False, "valid": True}}
    answer = p.engine.availability(start, end, contexts)
    assert answer["availability"] == "likely_free" and answer["horizon"] == "far"
    contexts[str(day)]["is_workday"] = True
    assert p.engine.availability(start, end, contexts)["availability"] == "likely_busy"
    assert not p.store.data["plans"]
    appointment = {"id": "confirmed", "start": start, "end": end, "flexibility": "locked"}
    assert p.engine.availability(start, end, contexts, [appointment])["availability"] == "conflict_locked"


@pytest.mark.parametrize("days", [8, 60, 364])
async def test_api_supports_far_dates_without_day_plan_side_effects(tmp_path, days):
    p = make(tmp_path)
    target = p.engine.now() + timedelta(days=days)
    answer = await p.api_availability(target.isoformat())
    assert answer["success"] and answer["data"]["horizon"] == "far"
    assert not p.store.data["plans"]


async def test_near_query_does_not_claim_daily_intent_attempt(tmp_path):
    p = make(tmp_path)
    answer = await p.api_availability((p.engine.now() + timedelta(hours=1)).isoformat())
    assert answer["success"] and answer["data"]["horizon"] == "near"
    assert not p.store.data["plans"]


async def test_far_mutual_appointment_is_hard_even_when_marked_soft(tmp_path):
    from conftest import module

    p = make(tmp_path)
    target = p.engine.now() + timedelta(days=30)
    p.ctx.api.get.return_value = True

    async def api(name, **kwargs):
        if name.endswith("get_day_context"):
            return module.result({"valid": True, "is_workday": False})
        return module.result(
            {
                "items": [
                    {
                        "id": "a",
                        "start": target.isoformat(),
                        "end": (target + timedelta(hours=1)).isoformat(),
                        "ownership": "mutual",
                        "flexibility": "soft",
                    }
                ]
            }
        )

    p.ctx.api.call = AsyncMock(side_effect=api)
    response = await p.api_availability(target.isoformat())
    assert response["data"]["availability"] == "conflict_locked"
    assert "ownership" not in str(response["data"]["conflicts"])
