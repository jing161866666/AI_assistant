"""一周演示：展开日程、看空档、跑一遍规则版排期。

运行（在 python/ 目录下）：
    python examples/week_demo.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from study_core import (  # noqa: E402
    AUTUMN_2026,
    ScheduleRow,
    build_teaching_days,
    each_date,
    expand_occurrences,
    free_slots,
    plan_study,
    study_allowed_events,
    weekday_of,
)

TERM = AUTUMN_2026
WEEK_START, WEEK_END = "2026-10-05", "2026-10-11"  # 第 3 周：国庆假期 + 10/10 调休

WD = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def demo_rows() -> list[ScheduleRow]:
    rows = [
        ScheduleRow(
            id=1,
            title="大学物理(B)II",
            start_time="14:00",
            end_time="15:40",
            weekday=3,
            recurring=True,
            week_start=1,
            week_end=16,
            course_code="PHY",
        ),
        ScheduleRow(
            id=2,
            title="计算机组成原理",
            start_time="09:50",
            end_time="12:15",
            weekday=2,
            recurring=True,
            week_start=1,
            week_end=16,
            course_code="CO",
        ),
    ]
    for w in range(1, 8):
        rows.append(
            ScheduleRow(
                id=10 + w,
                title="睡觉",
                start_time="23:30",
                end_time="07:00",
                weekday=w,
                recurring=True,
                week_start=1,
                week_end=18,
                category="rest",
            )
        )
    return rows


def main() -> None:
    rows = demo_rows()
    days = build_teaching_days(TERM)
    occs = expand_occurrences(
        TERM, rows, (), days, start=WEEK_START, end=WEEK_END
    )
    by_date: dict[str, list] = {}
    for o in occs:
        by_date.setdefault(o.date, []).append(o)

    print(f"学期：{TERM.name}（第 1 周周一 {TERM.start_date}）")
    print(f"区间：{WEEK_START} ~ {WEEK_END}\n")

    for d in each_date(WEEK_START, WEEK_END):
        mark = ""
        if not study_allowed_events(TERM.events, d):
            mark = "  ← 假期，不排学习"
        print(f"{d} {WD[weekday_of(d) - 1]}{mark}")
        for o in by_date.get(d, []):
            flag = " [调休]" if o.from_makeup else ""
            print(f"  {o.start}-{o.end}  {o.title}{flag}")
        if study_allowed_events(TERM.events, d):
            slots = free_slots(occs, d, min_minutes=25)
            if slots:
                text = "、".join(f"{s.start}-{s.end}" for s in slots)
                print(f"  空档：{text}")
        print()

    plan = plan_study(
        start=WEEK_START,
        end=WEEK_END,
        term=TERM,
        rows=rows,
        teaching_days=days,
        weights=[("PHY", 0.6), ("CO", 0.3)],
        names={"PHY": "大学物理(B)II", "CO": "计算机组成原理"},
        per_day_minutes=120,
        min_chunk=25,
        max_chunk=60,
        courses=["PHY", "CO"],
    )
    print("规则版排期（每天 120 分钟，单次 ≤60，块间休息 5）：")
    for b in plan:
        print(f"  {b.date} {b.start}-{b.end}  {b.minutes:>2} 分钟  [{b.kind}] {b.label}")


if __name__ == "__main__":
    main()
