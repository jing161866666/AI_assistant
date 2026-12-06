"""学期与校历：把 `AcademicTerm` 写进库、从库里读回，供排期与周视图使用。"""

from __future__ import annotations

from .academic import SEU_CLASS_SLOTS, build_teaching_days, each_date
from .db import Store
from .models import AcademicTerm, DayOverride, PeriodEvent, TeachingDay
from .timeutil import add_days


def import_calendar(store: Store, term: AcademicTerm) -> dict[str, int]:
    """幂等导入：学期名相同则更新，事件/教学日/节次整段重建。"""

    row = store.one("SELECT id FROM term WHERE name = ?", (term.name,))
    if row:
        term_id = int(row["id"])
        store.x(
            "UPDATE term SET start_date = ?, total_weeks = ?, is_active = 1 WHERE id = ?",
            (term.start_date, term.total_weeks, term_id),
        )
    else:
        term_id = store.x(
            "INSERT INTO term (name, start_date, total_weeks, is_active) VALUES (?,?,?,1)",
            (term.name, term.start_date, term.total_weeks),
        )
    store.x("UPDATE term SET is_active = 0 WHERE id <> ?", (term_id,))

    store.x("DELETE FROM term_event WHERE term_id = ?", (term_id,))
    for ev in term.events:
        store.x(
            """INSERT INTO term_event (term_id, kind, start_date, end_date, name, study_allowed)
               VALUES (?,?,?,?,?,?)""",
            (term_id, ev.kind, ev.start, ev.end, ev.name, 1 if ev.study_allowed else 0),
        )

    last_day = add_days(term.start_date, term.total_weeks * 7 - 1)
    store.x("DELETE FROM teaching_day WHERE date BETWEEN ? AND ?", (term.start_date, last_day))
    for d in build_teaching_days(term):
        store.x(
            """INSERT INTO teaching_day (date, kind, week, weekday, note)
               VALUES (?,?,?,?,?)
               ON CONFLICT(date) DO UPDATE SET kind=excluded.kind, week=excluded.week,
                 weekday=excluded.weekday, note=excluded.note""",
            (d.date, d.kind, d.week, d.weekday, d.note),
        )

    store.x("DELETE FROM class_slot")
    for s in SEU_CLASS_SLOTS:
        store.x(
            "INSERT INTO class_slot (period, start_time, end_time) VALUES (?,?,?)",
            (s.period, s.start, s.end),
        )
    store.event("calendar_imported", ref_type="term", ref_id=term_id, payload={"name": term.name})
    return {"term_id": term_id, "events": len(term.events), "teaching_days": len(build_teaching_days(term))}


def active_term(store: Store) -> AcademicTerm:
    row = store.one("SELECT * FROM term WHERE is_active = 1 ORDER BY id DESC LIMIT 1")
    if row is None:
        raise RuntimeError("未设置学期。日程表需要学期起始日才能把「第 N 周」换算成日期。")
    events = tuple(
        PeriodEvent(
            kind=r["kind"],
            start=r["start_date"],
            end=r["end_date"],
            name=r["name"] or "",
            study_allowed=bool(r["study_allowed"]),
            suppress_classes=r["kind"] in ("holiday", "sports", "exam_period", "vacation"),
            day_kind=(
                "suspended" if r["kind"] in ("sports", "exam_period") else "holiday"
                if r["kind"] in ("holiday", "vacation")
                else None
            ),
        )
        for r in store.q("SELECT * FROM term_event WHERE term_id = ? ORDER BY start_date", (row["id"],))
    )
    overrides = tuple(
        DayOverride(
            date=r["date"],
            kind="makeup",
            week=r["week"],
            weekday=r["weekday"],
            note=r["note"],
        )
        for r in store.q(
            "SELECT * FROM teaching_day WHERE kind = 'makeup' ORDER BY date"
        )
    )
    return AcademicTerm(
        name=row["name"],
        start_date=row["start_date"],
        total_weeks=int(row["total_weeks"]),
        events=events,
        overrides=overrides,
        notes=(),
    )


def teaching_days(store: Store, start: str, end: str) -> list[TeachingDay]:
    return [
        TeachingDay(
            date=r["date"],
            kind=r["kind"],
            week=r["week"],
            weekday=r["weekday"],
            note=r["note"],
        )
        for r in store.q(
            "SELECT * FROM teaching_day WHERE date BETWEEN ? AND ? ORDER BY date", (start, end)
        )
    ]


def teaching_day_kind(store: Store, date: str) -> str | None:
    row = store.one("SELECT kind FROM teaching_day WHERE date = ?", (date,))
    return row["kind"] if row else None


def is_study_allowed(store: Store, date: str) -> bool:
    """寒暑假不可排学习；其余（含考试周）都允许。"""

    row = store.one(
        "SELECT study_allowed FROM term_event WHERE start_date <= ? AND end_date >= ? LIMIT 1",
        (date, date),
    )
    return True if row is None else bool(row["study_allowed"])


def calendar_range(term: AcademicTerm) -> list[str]:
    return each_date(term.start_date, add_days(term.start_date, term.total_weeks * 7 - 1))
