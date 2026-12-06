"""东南大学 2026—2027 学年校历（先验知识，随应用内置）。

来源与 TS 版一致：学校官方校历。这些规则无法从任何课表截图推导出来，
必须作为常量内置，否则每次算「某天有没有课」都会错。

三种教学日：
- holiday   放假日 → 当天无课
- suspended 停课日 → 当天无课且不补
- makeup    调休日 → 当天按「第 week 周星期 weekday」的课表上课
"""

from __future__ import annotations

from datetime import timedelta

from .models import AcademicTerm, ClassSlot, DayOverride, PeriodEvent
from .timeutil import parse_date

SEU_CLASS_SLOTS: tuple[ClassSlot, ...] = (
    ClassSlot(1, "08:00", "08:45"),
    ClassSlot(2, "08:50", "09:35"),
    ClassSlot(3, "09:50", "10:35"),
    ClassSlot(4, "10:40", "11:25"),
    ClassSlot(5, "11:30", "12:15"),
    ClassSlot(6, "14:00", "14:45"),
    ClassSlot(7, "14:50", "15:35"),
    ClassSlot(8, "15:50", "16:35"),
    ClassSlot(9, "16:40", "17:25"),
    ClassSlot(10, "17:30", "18:15"),
    ClassSlot(11, "19:00", "19:45"),
    ClassSlot(12, "19:50", "20:35"),
    ClassSlot(13, "20:40", "21:25"),
)

AUTUMN_2026 = AcademicTerm(
    name="2026-2027-1",
    start_date="2026-09-21",
    total_weeks=18,
    events=(
        PeriodEvent(
            "holiday", "2026-09-25", "2026-09-27", "中秋节（放假，不调休）", True, True, "holiday"
        ),
        PeriodEvent(
            "holiday",
            "2026-10-01",
            "2026-10-07",
            "国庆节（放假；9/20、10/10 调休补课）",
            True,
            True,
            "holiday",
        ),
        PeriodEvent("sports", "2026-11-05", "2026-11-07", "校运会（停课，不补）", True, True, "suspended"),
        PeriodEvent(
            "exam_period",
            "2027-01-11",
            "2027-01-24",
            "停课复习考试（第 17-18 周）",
            True,
            True,
            "suspended",
        ),
        PeriodEvent(
            "vacation", "2027-01-25", "2027-02-21", "学生寒假", False, True, "holiday"
        ),
    ),
    overrides=(
        DayOverride(
            "2026-09-20", "makeup", week=3, weekday=2, note="国庆调休：周日补 10/6（第3周周二）的课"
        ),
        DayOverride(
            "2026-10-10", "makeup", week=3, weekday=3, note="国庆调休：周六补 10/7（第3周周三）的课"
        ),
    ),
    notes=(
        "本科生暑期学校 2026.8.24–9.19",
        "在校生注册 8 月 24–28 日",
        "秋季学期上课 9 月 20 日（当日为调休补课日）",
        "中秋节 9/25–27 放假，不调休",
        "国庆节 10/1–7 放假；9/20 补 10/6 的课，10/10 补 10/7 的课",
        "校运会 11/5–7，停课不补",
        "停课复习考试 1/11–24；学生寒假 1/25–2/21",
    ),
)

SPRING_2027 = AcademicTerm(
    name="2026-2027-2",
    start_date="2027-02-22",
    total_weeks=18,
    events=(
        PeriodEvent("exam_period", "2027-06-14", "2027-06-27", "停课复习考试", True, True, "suspended"),
        PeriodEvent("vacation", "2027-06-28", "2027-08-15", "学生暑假", False, True, "holiday"),
    ),
    overrides=(),
    notes=("春季学期上课 2 月 22 日", "毕业典礼 6 月 22–23 日"),
)

SEU_CALENDAR = {
    "school": "东南大学",
    "academic_year": "2026-2027",
    "terms": (AUTUMN_2026, SPRING_2027),
}


def each_date(start: str, end: str) -> list[str]:
    """把日期区间展开成逐日列表（含两端）。"""

    cur = parse_date(start)
    last = parse_date(end)
    out: list[str] = []
    while cur <= last:
        out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def build_teaching_days(term: AcademicTerm) -> list[DayOverride]:
    """由 period_events + overrides 生成逐日 teaching_day 记录。

    显式 overrides 优先级更高（调休日会覆盖掉误生成的停课）。
    """

    days: dict[str, DayOverride] = {}
    for ev in term.events:
        if not ev.suppress_classes:
            continue
        for d in each_date(ev.start, ev.end):
            days[d] = DayOverride(date=d, kind=ev.day_kind or "holiday", note=ev.name)
    for ov in term.overrides:
        days[ov.date] = ov
    return [days[k] for k in sorted(days)]


def active_term(name: str | None = None) -> AcademicTerm:
    """按学期名取校历；不给名字就取秋季（与当前学期一致）。"""

    if not name:
        return AUTUMN_2026
    for t in SEU_CALENDAR["terms"]:
        if t.name == name:
            return t
    raise KeyError(f"没有这个学期：{name}")
