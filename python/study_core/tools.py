"""通用工具入口：`POST /api/tools/{name}` 背后的分发器。

对应 TS 的 `src/schedule/tools.ts` 的 `runTool`。工具名与参数保持一致：
schedule_view / schedule_add / schedule_update / schedule_remove /
schedule_find_free / schedule_plan_study / schedule_apply_plan / preference_set

模型侧的工具调用（function calling 循环）属于 TS 的 agent 层，这里提供的是
与 `/api/tools/:name` 等价的执行入口：给定工具名和参数，执行并返回结果。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .db import Store
from .planning import parse_investment, plan_study
from .repo_habit import list_habits
from .repo_schedule import add_preference, delete_schedule, insert_schedule, list_capacity, list_exceptions, list_preferences, list_schedules, update_schedule
from .repo_subject import list_subjects
from .repo_term import active_term, teaching_days
from .schedule import busy_intervals_of, expand_occurrences, free_slots, read_study_limits
from .timeutil import add_days, resolve_week, to_min, weekday_of

WEEKDAY_NAMES = ("一", "二", "三", "四", "五", "六", "日")

TOOL_NAMES = (
    "schedule_view",
    "schedule_add",
    "schedule_update",
    "schedule_remove",
    "schedule_find_free",
    "schedule_plan_study",
    "schedule_apply_plan",
    "preference_set",
)


def _weekday_name(date: str) -> str:
    return WEEKDAY_NAMES[weekday_of(date) - 1]


def _block_json(row, occ) -> dict[str, Any]:
    return {
        "id": occ.schedule_id,
        "title": occ.title,
        "start": occ.start,
        "end": occ.end,
        "category": occ.category,
        "intent": occ.intent,
        "flexibility": row.flexibility if row else None,
        "recurring": int(row.recurring) if row else None,
        "weekday_no": row.weekday if row else None,
        "date": row.date if row else None,
        "week_start": row.week_start if row else None,
        "week_end": row.week_end if row else None,
        "week_parity": row.week_parity if row else None,
        "location": row.location if row else None,
        "source": row.source if row else None,
        "locked": int(row.locked) if row else None,
        "fromException": occ.from_exception,
        "fromMakeup": occ.from_makeup,
    }


def _days(store: Store, start: str, end: str) -> list[dict[str, Any]]:
    term = active_term(store)
    rows = list_schedules(store)
    by_id = {r.id: r for r in rows}
    occs = expand_occurrences(
        term, rows, list_exceptions(store), teaching_days(store, start, end), start=start, end=end
    )
    prefs = list_preferences(store)
    days: list[dict[str, Any]] = []
    d = start
    while d <= end:
        days.append(
            {
                "date": d,
                "weekday": _weekday_name(d),
                "week": resolve_week(d, term.start_date),
                "blocks": [_block_json(by_id.get(o.schedule_id), o) for o in occs if o.date == d],
                "free": [
                    {
                        "start": s.start,
                        "end": s.end,
                        "minutes": s.minutes,
                        "warning": s.reason if s.penalty > 0 else None,
                    }
                    for s in free_slots(occs, d, prefs)
                ],
            }
        )
        d = add_days(d, 1)
    return days


def _plan_weights(store: Store) -> list[tuple[str, float]]:
    weights: list[tuple[str, float]] = []
    for h in list_habits(store, dimensions=["investment"], active_only=True):
        w = parse_investment(str(h["value"]))
        if w is not None and h["course_code"]:
            weights.append((h["course_code"], w))
    return weights


def run_tool(store: Store, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """按名字执行一个工具；未知工具/参数不合法抛 ValueError。"""

    if name not in TOOL_NAMES:
        raise ValueError(f"未知工具: {name}")
    a = dict(args or {})
    term = active_term(store)

    if name == "schedule_view":
        start = str(a.get("from") or "")
        if not start:
            raise ValueError("from 必填（YYYY-MM-DD）")
        end = str(a.get("to") or start)
        return {"days": _days(store, start, end)}

    if name == "schedule_add":
        weekday = a.get("weekday")
        row = insert_schedule(
            store,
            title=str(a.get("title") or ""),
            category=str(a.get("category") or "life"),
            type=str(a.get("type") or "other"),
            weekday=weekday,
            date=a.get("date"),
            start_time=str(a.get("start_time") or ""),
            end_time=str(a.get("end_time") or ""),
            week_start=int(a.get("week_start") or 1),
            week_end=int(a.get("week_end") or term.total_weeks),
            week_parity=str(a.get("week_parity") or "all"),
            flexibility=int(a.get("flexibility") or 0),
            intent=a.get("intent"),
            location=a.get("location"),
            recurring=weekday is not None,
            source="generated",
            locked=False,
        )
        return {"ok": True, "id": row.id}

    if name == "schedule_update":
        sid = int(a.get("id") or 0)
        patch: dict[str, Any] = {"locked": True}
        for key in ("start_time", "end_time", "weekday", "flexibility", "intent"):
            if key in a and a[key] is not None:
                patch[key] = a[key]
        row = update_schedule(store, sid, **patch)
        return {"ok": True, "id": row.id, "locked": True}

    if name == "schedule_remove":
        sid = int(a.get("id") or 0)
        return {"ok": True, "removed": delete_schedule(store, sid)}

    if name == "schedule_find_free":
        start = str(a.get("from") or "")
        if not start:
            raise ValueError("from 必填")
        end = str(a.get("to") or start)
        min_minutes = int(a.get("min_minutes") or 30)
        term = active_term(store)
        occs = expand_occurrences(
            term,
            list_schedules(store),
            list_exceptions(store),
            teaching_days(store, start, end),
            start=start,
            end=end,
        )
        out = []
        d = start
        while d <= end:
            slots = [
                {"start": s.start, "end": s.end, "minutes": s.minutes}
                for s in free_slots(occs, d, list_preferences(store), min_minutes=min_minutes)
                if s.penalty == 0
            ]
            if slots:
                out.append({"date": d, "weekday": _weekday_name(d), "slots": slots})
            d = add_days(d, 1)
        return {"days": out}

    if name == "schedule_plan_study":
        start = str(a.get("from") or "")
        end = str(a.get("to") or "")
        if not start or not end:
            raise ValueError("from / to 必填")
        per_day = int(a.get("minutes_per_day") or 120)
        blocks = plan_study(
            start=start,
            end=end,
            term=term,
            rows=list_schedules(store),
            exceptions=list_exceptions(store),
            teaching_days=teaching_days(store, start, end),
            prefs=list_preferences(store),
            limits=read_study_limits(list_capacity(store)),
            weights=_plan_weights(store),
            names={s.course_code: s.course_name for s in list_subjects(store)},
            per_day_minutes=per_day,
        )
        return {
            "blocks": [
                {
                    "date": b.date,
                    "start": b.start,
                    "end": b.end,
                    "minutes": b.minutes,
                    "course_code": b.course_code,
                    "kind": b.kind,
                    "label": b.label,
                }
                for b in blocks
            ]
        }

    if name == "schedule_apply_plan":
        blocks = a.get("blocks") or []
        if not isinstance(blocks, list) or not blocks:
            raise ValueError("blocks 必填且不能为空")
        ids: list[int] = []
        skipped: list[dict[str, Any]] = []
        for blk in blocks:
            if not isinstance(blk, dict):
                continue
            date = str(blk.get("date") or "")
            start = str(blk.get("start") or "")
            end = str(blk.get("end") or "")
            if not date or not start or not end:
                skipped.append({"block": blk, "reason": "缺日期或时间"})
                continue
            occs = expand_occurrences(
                term,
                list_schedules(store),
                list_exceptions(store),
                teaching_days(store, date, date),
                start=date,
                end=date,
            )
            s, e = to_min(start), to_min(end)
            clash = any(s < be and e > bs for bs, be in busy_intervals_of(occs, date))
            if clash:
                skipped.append({"block": blk, "reason": "与已有安排重叠"})
                continue
            row = insert_schedule(
                store,
                title=str(blk.get("title") or "学习计划"),
                type="plan",
                category="plan",
                date=date,
                start_time=start,
                end_time=end,
                recurring=False,
                flexibility=2,
                source="generated",
                locked=False,
            )
            ids.append(row.id)
        return {"ok": True, "ids": ids, "skipped": skipped}

    if name == "preference_set":
        try:
            add_preference(
                store,
                weekday_from=int(a.get("weekday_from") or 1),
                weekday_to=int(a.get("weekday_to") or 7),
                start_time=a.get("start_time"),
                end_time=a.get("end_time"),
                mode=str(a.get("mode") or "avoid"),
                applies_to=str(a.get("applies_to") or "study"),
                strength=int(a.get("strength") or 2),
                reason=a.get("reason"),
            )
        except ValueError as e:
            raise ValueError(str(e)) from e
        return {"ok": True}

    raise ValueError(f"工具未实现: {name}")  # pragma: no cover
