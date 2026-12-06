"""日程读写：把库里的行转成第一阶段那套纯函数能吃的 dataclass，再算周视图。

写入只做「确定性」的事：格式校验、周次边界、冲突提示；用户想加什么由用户决定。
"""

from __future__ import annotations

from typing import Any

from .db import Store
from .models import (
    CapacityRule,
    Conflict,
    ExceptionRow,
    Occurrence,
    Preference,
    ScheduleRow,
    Slot,
)
from .repo_term import active_term, teaching_days
from .schedule import (
    detect_conflicts,
    expand_occurrences,
    free_slots,
    validate_schedule_values,
)
from .timeutil import add_days, weekday_of

COLS = (
    "title",
    "type",
    "category",
    "source",
    "course_code",
    "teacher",
    "weekday",
    "date",
    "start_time",
    "end_time",
    "location",
    "recurring",
    "week_start",
    "week_end",
    "week_parity",
    "flexibility",
    "intent",
    "energy",
    "locked",
    "priority",
)

DEFAULTS: dict[str, Any] = {
    "title": "",
    "start_time": "",
    "end_time": "",
    "type": "course",
    "category": "academic",
    "source": "manual",
    "course_code": None,
    "teacher": None,
    "weekday": None,
    "date": None,
    "location": None,
    "recurring": False,
    "week_start": 1,
    "week_end": 16,
    "week_parity": "all",
    "flexibility": 0,
    "intent": None,
    "energy": None,
    "locked": False,
    "priority": 0,
}


def _to_schedule(r) -> ScheduleRow:
    return ScheduleRow(
        id=int(r["id"]),
        title=r["title"],
        start_time=r["start_time"] or "",
        end_time=r["end_time"] or "",
        type=r["type"],
        category=r["category"],
        source=r["source"],
        course_code=r["course_code"],
        teacher=r["teacher"],
        weekday=r["weekday"],
        date=r["date"],
        location=r["location"],
        recurring=bool(r["recurring"]),
        week_start=int(r["week_start"]),
        week_end=int(r["week_end"]),
        week_parity=r["week_parity"],
        flexibility=int(r["flexibility"]),
        intent=r["intent"],
        energy=r["energy"],
        locked=bool(r["locked"]),
        priority=int(r["priority"]),
        raw_text=r["raw_text"],
    )


def _to_exception(r) -> ExceptionRow:
    return ExceptionRow(
        id=int(r["id"]),
        schedule_id=r["schedule_id"],
        date=r["date"],
        kind=r["kind"],
        new_date=r["new_date"],
        new_start=r["new_start"],
        new_end=r["new_end"],
        note=r["note"],
    )


def _to_preference(r) -> Preference:
    return Preference(
        id=int(r["id"]),
        weekday_from=int(r["weekday_from"]),
        weekday_to=int(r["weekday_to"]),
        start_time=r["start_time"],
        end_time=r["end_time"],
        mode=r["mode"],
        applies_to=r["applies_to"],
        strength=int(r["strength"]),
        reason=r["reason"],
    )


def _to_capacity(r) -> CapacityRule:
    return CapacityRule(
        id=int(r["id"]),
        period=r["period"],
        metric=r["metric"],
        min_value=r["min_value"],
        max_value=r["max_value"],
        note=r["note"],
    )


# ───────────────────────── 读 ─────────────────────────


def list_schedules(store: Store) -> list[ScheduleRow]:
    return [
        _to_schedule(r)
        for r in store.q("SELECT * FROM schedule ORDER BY weekday, start_time")
    ]


def get_schedule(store: Store, schedule_id: int) -> ScheduleRow | None:
    row = store.one("SELECT * FROM schedule WHERE id = ?", (schedule_id,))
    return _to_schedule(row) if row else None


def list_exceptions(store: Store) -> list[ExceptionRow]:
    return [_to_exception(r) for r in store.q("SELECT * FROM schedule_exception ORDER BY date")]


def list_preferences(store: Store) -> list[Preference]:
    return [
        _to_preference(r)
        for r in store.q("SELECT * FROM time_preference ORDER BY weekday_from, start_time")
    ]


def list_capacity(store: Store) -> list[CapacityRule]:
    return [_to_capacity(r) for r in store.q("SELECT * FROM capacity_rule")]


# ───────────────────────── 写 ─────────────────────────


def _validated(store: Store, values: dict[str, Any]) -> dict[str, Any]:
    merged = {**DEFAULTS, **values}
    term = active_term(store)
    errs = validate_schedule_values(merged, term.total_weeks)
    if errs:
        raise ValueError("；".join(errs))
    return merged


def insert_schedule(store: Store, **values: Any) -> ScheduleRow:
    merged = _validated(store, values)
    cols = ", ".join(COLS)
    marks = ", ".join("?" for _ in COLS)
    sid = store.x(
        f"INSERT INTO schedule ({cols}) VALUES ({marks})",
        tuple(
            (1 if merged[c] else 0) if c in ("recurring", "locked") else merged[c] for c in COLS
        ),
    )
    store.event(
        "schedule_created",
        ref_type="schedule",
        ref_id=sid,
        payload={"title": merged["title"], "category": merged["category"]},
    )
    return get_schedule(store, sid)  # type: ignore[return-value]


def update_schedule(store: Store, schedule_id: int, **patch: Any) -> ScheduleRow:
    current = get_schedule(store, schedule_id)
    if current is None:
        raise ValueError(f"日程 {schedule_id} 不存在")
    merged = {**DEFAULTS, **{c: getattr(current, _attr(c)) for c in COLS}, **patch}
    term = active_term(store)
    errs = validate_schedule_values(merged, term.total_weeks)
    if errs:
        raise ValueError("；".join(errs))
    sets = ", ".join(f"{c} = ?" for c in COLS)
    store.x(
        f"UPDATE schedule SET {sets} WHERE id = ?",
        tuple(
            (1 if merged[c] else 0) if c in ("recurring", "locked") else merged[c]
            for c in COLS
        )
        + (schedule_id,),
    )
    store.event("schedule_updated", ref_type="schedule", ref_id=schedule_id, payload={"title": merged["title"]})
    return get_schedule(store, schedule_id)  # type: ignore[return-value]


def delete_schedule(store: Store, schedule_id: int) -> bool:
    cur = store.conn.execute("DELETE FROM schedule WHERE id = ?", (schedule_id,))
    store.conn.commit()
    if cur.rowcount:
        store.event("schedule_deleted", ref_type="schedule", ref_id=schedule_id)
    return bool(cur.rowcount)


def add_exception(
    store: Store,
    *,
    date: str,
    kind: str,
    schedule_id: int | None = None,
    new_date: str | None = None,
    new_start: str | None = None,
    new_end: str | None = None,
    note: str | None = None,
) -> int:
    if kind not in ("cancel", "reschedule", "extra"):
        raise ValueError("例外类型只能是 cancel / reschedule / extra")
    eid = store.x(
        """INSERT INTO schedule_exception (schedule_id, date, kind, new_date, new_start, new_end, note)
           VALUES (?,?,?,?,?,?,?)""",
        (schedule_id, date, kind, new_date, new_start, new_end, note),
    )
    store.event("schedule_exception_added", ref_type="schedule_exception", ref_id=eid, payload={"kind": kind})
    return eid


def add_preference(
    store: Store,
    *,
    weekday_from: int,
    weekday_to: int,
    mode: str,
    start_time: str | None = None,
    end_time: str | None = None,
    applies_to: str = "study",
    strength: int = 1,
    reason: str | None = None,
) -> int:
    if mode not in ("avoid", "prefer"):
        raise ValueError("偏好模式只能是 avoid / prefer")
    if not (1 <= weekday_from <= 7 and 1 <= weekday_to <= 7):
        raise ValueError("星期范围是 1–7")
    pid = store.x(
        """INSERT INTO time_preference
           (weekday_from, weekday_to, start_time, end_time, mode, applies_to, strength, reason)
           VALUES (?,?,?,?,?,?,?,?)""",
        (weekday_from, weekday_to, start_time, end_time, mode, applies_to, strength, reason),
    )
    store.event("time_preference_added", ref_type="time_preference", ref_id=pid)
    return pid


def set_capacity(
    store: Store, metric: str, max_value: int | None, *, period: str = "day", note: str | None = None
) -> None:
    row = store.one(
        "SELECT id FROM capacity_rule WHERE period = ? AND metric = ? LIMIT 1", (period, metric)
    )
    if row:
        store.x("UPDATE capacity_rule SET max_value = ?, note = COALESCE(?, note) WHERE id = ?", (max_value, note, row["id"]))
    else:
        store.x(
            "INSERT INTO capacity_rule (period, metric, max_value, note) VALUES (?,?,?,?)",
            (period, metric, max_value, note),
        )
    store.event("capacity_set", payload={"period": period, "metric": metric, "max": max_value})


def _attr(col: str) -> str:
    return col


# ───────────────────────── 视图 ─────────────────────────


def list_occupiable(store: Store) -> list[ScheduleRow]:
    """可被学习计划占用的日程（flexibility = 2），按界面显示顺序返回。"""

    rows = store.q(
        "SELECT * FROM schedule WHERE flexibility = 2 ORDER BY recurring DESC, weekday, date, start_time"
    )
    return [_to_schedule(r) for r in rows]


def delete_occupiable(store: Store) -> list[ScheduleRow]:
    """批量删掉可被占用的日程（全学期），每条都记 event。"""

    removed = list_occupiable(store)
    for row in removed:
        store.x("DELETE FROM schedule WHERE id = ?", (row.id,))
        store.event("schedule_remove", ref_type="schedule", ref_id=row.id, payload={"title": row.title})
    store.event("schedule_bulk_remove", ref_type="schedule", payload={"flexibility": 2, "deleted": len(removed)})
    return removed


def occurrences(store: Store, start: str, end: str) -> list[Occurrence]:
    term = active_term(store)
    return expand_occurrences(
        term,
        list_schedules(store),
        list_exceptions(store),
        teaching_days(store, start, end),
        start=start,
        end=end,
    )


def conflicts(store: Store, start: str, end: str) -> list[Conflict]:
    return detect_conflicts(occurrences(store, start, end))


def week_view(store: Store, start: str, end: str, *, min_minutes: int = 25) -> dict[str, Any]:
    """周视图：每天的时间块、空档、冲突，一次算好给前端/CLI。"""

    occs = occurrences(store, start, end)
    prefs = list_preferences(store)
    by_date: dict[str, list[Occurrence]] = {}
    for o in occs:
        by_date.setdefault(o.date, []).append(o)

    days: list[dict[str, Any]] = []
    d = start
    while d <= end:
        days.append(
            {
                "date": d,
                "weekday": weekday_of(d),
                "occurrences": by_date.get(d, []),
                "free": free_slots(occs, d, prefs, min_minutes=min_minutes),
            }
        )
        d = add_days(d, 1)

    return {"start": start, "end": end, "days": days, "conflicts": detect_conflicts(occs)}
