"""日程展开、时间轴、冲突与空闲时段：与 TS 版 `src/schedule/service.ts` 对齐。

全部是纯函数：数据库里的行由调用方读出来、以 dataclass 传进来，
因此这里可以脱离 SQLite 单测，也可以被 FastAPI / CLI / 脚本直接复用。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

from .models import (
    AcademicTerm,
    CapacityRule,
    Conflict,
    ExceptionRow,
    Occurrence,
    Preference,
    QuietWindow,
    ScheduleRow,
    Slot,
    TeachingDay,
)
from .timeutil import (
    DAY_MINUTES,
    add_days,
    date_of_week,
    hhmm_ok,
    is_real_date,
    merge_intervals,
    parity_ok,
    parse_date,
    resolve_week,
    subtract_intervals,
    to_min,
    to_time,
    weekday_of,
)

CATEGORIES = ("academic", "life", "work", "rest", "plan")
PARITIES = ("all", "odd", "even")


# ───────────────────────── 展开到具体日期 ─────────────────────────


def _materialize(row: ScheduleRow, date: str, start: str, end: str) -> Occurrence:
    return Occurrence(
        schedule_id=row.id,
        date=date,
        start=start,
        end=end,
        minutes=to_min(end) - to_min(start),
        title=row.title,
        category=row.category,
        type=row.type,
        course_code=row.course_code,
        flexibility=row.flexibility,
        locked=row.locked,
        intent=row.intent,
    )


def expand_occurrences(
    term: AcademicTerm,
    rows: Sequence[ScheduleRow],
    exceptions: Sequence[ExceptionRow] = (),
    teaching_days: Sequence[TeachingDay] = (),
    *,
    start: str,
    end: str,
) -> list[Occurrence]:
    """把重复日程展开成 [start, end] 区间内每天的具体时间块。

    依次处理：周次范围 → 单双周 → 例外（停课/调课/加课）。
    调休日不在学期周范围内（9/20 是周日、在开学前），所以先查 override，
    再决定「今天算第几周、按星期几上课」。
    """

    days = {t.date: t for t in teaching_days}
    by_id = {r.id: r for r in rows}
    out: list[Occurrence] = []

    d = start
    while parse_date(d) <= parse_date(end):
        ov = days.get(d)
        if ov is not None and ov.kind in ("holiday", "suspended"):
            d = add_days(d, 1)
            continue

        if ov is not None and ov.kind == "makeup":
            if ov.week is None or ov.weekday is None:
                d = add_days(d, 1)
                continue
            wk, wdn = ov.week, ov.weekday
        else:
            wk = resolve_week(d, term.start_date)
            wdn = weekday_of(d)
            if wk < 1 or wk > term.total_weeks:
                d = add_days(d, 1)
                continue

        for r in rows:
            if not r.start_time or not r.end_time:
                continue

            if r.recurring:
                if r.weekday != wdn:
                    continue
                if wk < r.week_start or wk > r.week_end:
                    continue
                if not parity_ok(r.week_parity, wk):
                    continue
                cancelled = any(
                    e.schedule_id == r.id and e.date == d and e.kind in ("cancel", "reschedule")
                    for e in exceptions
                )
                if cancelled:
                    continue
                occ = _materialize(r, d, r.start_time, r.end_time)
                occ.from_makeup = ov is not None and ov.kind == "makeup"
                out.append(occ)
            elif r.date == d:
                out.append(_materialize(r, d, r.start_time, r.end_time))

        # 例外：调课到这一天 / 额外加课
        for e in exceptions:
            if e.kind == "cancel":
                continue
            lands_here = (e.kind == "reschedule" and e.new_date == d) or (
                e.kind == "extra" and e.date == d
            )
            if not lands_here:
                continue
            base = by_id.get(e.schedule_id) if e.schedule_id is not None else None
            s = e.new_start or (base.start_time if base else None)
            en = e.new_end or (base.end_time if base else None)
            if not s or not en:
                continue
            row = base or ScheduleRow(
                id=-1,
                title=e.note or "临时安排",
                start_time=s,
                end_time=en,
                type="other",
                category="life",
                source="manual",
                date=d,
                recurring=False,
                week_start=1,
                week_end=1,
                week_parity="all",
                flexibility=0,
                locked=True,
            )
            occ = _materialize(row, d, s, en)
            occ.from_exception = True
            out.append(occ)

        d = add_days(d, 1)

    out.sort(key=lambda o: (o.date, to_min(o.start)))
    return out


def busy_intervals_of(occs: Iterable[Occurrence], date: str) -> list[tuple[int, int]]:
    """某一天的占用区间。跨午夜的块（如睡觉 23:30–07:00）会拆到两天。"""

    out: list[tuple[int, int]] = []
    for o in occs:
        s, e = to_min(o.start), to_min(o.end)
        if e > s:
            if o.date == date:
                out.append((s, e))
        elif e < s:
            if o.date == date:
                out.append((s, DAY_MINUTES))
            if add_days(o.date, 1) == date:
                out.append((0, e))
    return out


# ───────────────────────── 空闲时段 ─────────────────────────


def free_slots(
    occs: Sequence[Occurrence],
    date: str,
    prefs: Sequence[Preference] = (),
    *,
    day_start: str = "07:00",
    day_end: str = "23:30",
    min_minutes: int = 25,
) -> list[Slot]:
    """空闲时段：先挖掉所有占用（含睡觉、打球），再按 avoid 偏好打惩罚分。"""

    start_min = to_min(day_start)
    end_min = to_min(day_end)
    gaps = subtract_intervals([(start_min, end_min)], busy_intervals_of(occs, date))
    wdn = weekday_of(date)

    slots: list[Slot] = []
    for s, e in gaps:
        if e - s < min_minutes:
            continue
        penalty = 0
        reasons: list[str] = []
        for p in prefs:
            if p.mode != "avoid":
                continue
            if wdn < p.weekday_from or wdn > p.weekday_to:
                continue
            if p.applies_to not in ("any", "study"):
                continue
            ps = to_min(p.start_time) if p.start_time else 0
            pe = to_min(p.end_time) if p.end_time else DAY_MINUTES
            overlap = min(e, pe) - max(s, ps)
            if overlap > 0:
                penalty += p.strength * 10
                reasons.append(p.reason or f"{p.start_time or '全天'} 起不想学")
        slots.append(
            Slot(
                start=to_time(s),
                end=to_time(e),
                minutes=e - s,
                penalty=penalty,
                reason="；".join(reasons) if reasons else None,
            )
        )
    return slots


def quiet_windows_for(prefs: Sequence[Preference], date: str) -> list[QuietWindow]:
    """某天「用户明确说了不想学」的时段（排期校验的硬排除）。"""

    wdn = weekday_of(date)
    out: list[QuietWindow] = []
    for p in prefs:
        if p.mode != "avoid":
            continue
        if wdn < p.weekday_from or wdn > p.weekday_to:
            continue
        if p.applies_to not in ("any", "study"):
            continue
        s = to_min(p.start_time) if p.start_time else 0
        e = to_min(p.end_time) if p.end_time else DAY_MINUTES
        if e <= s:
            continue
        label = f"{to_time(s)}-{p.end_time or '24:00'}"
        if p.reason:
            label = f"{label}（{p.reason}）"
        out.append(QuietWindow(weekday=wdn, start_min=s, end_min=e, label=label))
    return out


def list_quiet_windows(prefs: Sequence[Preference]) -> list[QuietWindow]:
    """不重复地列出所有「不想学」的时段（提示词用：按周几范围归并）。"""

    out: list[QuietWindow] = []
    for p in prefs:
        if p.mode != "avoid":
            continue
        if p.applies_to not in ("any", "study"):
            continue
        s = to_min(p.start_time) if p.start_time else 0
        e = to_min(p.end_time) if p.end_time else DAY_MINUTES
        if e <= s:
            continue
        label = f"{to_time(s)}-{p.end_time or '24:00'}"
        if p.reason:
            label = f"{label}（{p.reason}）"
        out.append(
            QuietWindow(
                weekday=p.weekday_from,
                weekday_to=p.weekday_to,
                start_min=s,
                end_min=e,
                label=label,
            )
        )
    return out


# ───────────────────────── 冲突检测 ─────────────────────────


def detect_conflicts(occs: Sequence[Occurrence]) -> list[Conflict]:
    out: list[Conflict] = []
    by_date: dict[str, list[Occurrence]] = {}
    for o in occs:
        by_date.setdefault(o.date, []).append(o)

    for date_, items in by_date.items():
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                a, b = items[i], items[j]
                s = max(to_min(a.start), to_min(b.start))
                e = min(to_min(a.end), to_min(b.end))
                if e > s:
                    out.append(
                        Conflict(
                            a=a.schedule_id,
                            b=b.schedule_id,
                            date=date_,
                            overlap_start=to_time(s),
                            overlap_end=to_time(e),
                            detail=f"「{a.title}」与「{b.title}」重叠 {e - s} 分钟",
                        )
                    )
    return out


# ───────────────────────── 校验与窗口 ─────────────────────────


def validate_schedule_values(values: Mapping[str, object], total_weeks: int) -> list[str]:
    """用户手动增删改日程的格式校验。校验失败返回人话，空列表表示通过。"""

    errs: list[str] = []
    title = str(values.get("title") or "").strip()
    if not title:
        errs.append("标题不能为空")
    elif len(title) > 40:
        errs.append("标题最多 40 个字")

    start_time = str(values.get("start_time") or "")
    end_time = str(values.get("end_time") or "")
    if not hhmm_ok(start_time):
        errs.append("开始时间要写成 HH:MM（00:00–23:59）")
    if not hhmm_ok(end_time):
        errs.append("结束时间要写成 HH:MM（00:00–23:59）")
    if start_time and start_time == end_time:
        errs.append("开始时间与结束时间不能相同（跨午夜请让结束时间早于开始时间）")

    if values.get("recurring"):
        weekday = values.get("weekday")
        if not isinstance(weekday, int) or not (1 <= weekday <= 7):
            errs.append("每周重复的日程必须指定星期几（1=周一 … 7=周日）")
        ws = values.get("week_start")
        we = values.get("week_end")
        if not isinstance(ws, int) or not isinstance(we, int):
            errs.append("周次范围必须是整数")
        else:
            if ws < 1:
                errs.append("起始周不能小于第 1 周")
            if we > total_weeks:
                errs.append(f"结束周不能超过本学期总周数（{total_weeks}）")
            if ws > we:
                errs.append("起始周不能大于结束周")
    elif not is_real_date(str(values.get("date") or "")):
        errs.append("一次性日程必须指定真实日期 YYYY-MM-DD（例如 2026-09-07）")

    if values.get("category") not in CATEGORIES:
        errs.append(f"类别只能是 {' / '.join(CATEGORIES)}")
    if values.get("week_parity") not in PARITIES:
        errs.append("单双周只能是 all / odd / even")
    if values.get("flexibility") not in (0, 1, 2):
        errs.append("可动性只能是 0 / 1 / 2")
    return errs


def window_of(term: AcademicTerm, row: ScheduleRow) -> tuple[str, str]:
    """这条日程实际会落到的日期窗口：用于冲突提示。"""

    if not row.recurring:
        d = row.date or ""
        return (d, d)
    ws = max(1, row.week_start)
    we = min(term.total_weeks, row.week_end)
    return (
        date_of_week(term.start_date, ws, 1),
        date_of_week(term.start_date, we, 7),
    )


def conflicts_for(
    term: AcademicTerm,
    rows: Sequence[ScheduleRow],
    exceptions: Sequence[ExceptionRow],
    teaching_days: Sequence[TeachingDay],
    schedule_id: int,
    *,
    limit: int = 5,
) -> list[Conflict]:
    row = next((r for r in rows if r.id == schedule_id), None)
    if row is None:
        return []
    start, end = window_of(term, row)
    if not start or not end or start > end:
        return []
    occs = expand_occurrences(
        term, rows, exceptions, teaching_days, start=start, end=end
    )
    return [c for c in detect_conflicts(occs) if schedule_id in (c.a, c.b)][:limit]


def slot_segments(
    slot_start: int,
    slot_end: int,
    windows: Sequence[tuple[int, int]],
    min_chunk: int,
) -> list[tuple[int, int, bool]]:
    """把一段空档按偏好时段切段；偏好段在前，其余段在后。"""

    if not windows or slot_end <= slot_start:
        return [(slot_start, slot_end, False)]

    prefs = [
        (max(slot_start, ws), min(slot_end, we))
        for ws, we in windows
        if min(slot_end, we) - max(slot_start, ws) >= min_chunk
    ]
    prefs.sort()

    merged: list[tuple[int, int]] = []
    for p in prefs:
        if merged and p[0] <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], p[1]))
        else:
            merged.append(p)

    all_segs: list[tuple[int, int, bool]] = []
    cur = slot_start
    for s, e in merged:
        if s > cur:
            all_segs.append((cur, s, False))
        all_segs.append((s, e, True))
        cur = max(cur, e)
    if cur < slot_end:
        all_segs.append((cur, slot_end, False))

    return [x for x in all_segs if x[2]] + [x for x in all_segs if not x[2]]


def read_study_limits(rules: Sequence[CapacityRule]) -> tuple[int, int]:
    """读「单次学习 / 单次休息」上限；没配过用默认值（60 / 5）。"""

    def pick(metric: str, fallback: int) -> int:
        for r in rules:
            if r.period == "day" and r.metric == metric and r.max_value is not None:
                return int(r.max_value)
        return fallback

    return pick("study_block_minutes", 60), pick("break_minutes", 5)


def study_allowed_events(
    events: Sequence[object], date: str
) -> bool:
    """该日期是否允许安排学习（寒暑假返回 False）。

    `events` 只要求有 start / end / study_allowed 三个属性（PeriodEvent 或库里读出的行）。
    """

    for e in events:
        if getattr(e, "start") <= date <= getattr(e, "end"):
            if not getattr(e, "study_allowed"):
                return False
    return True
