"""时间工具：全部是纯函数，与 TS 版 `src/schedule/service.ts` 顶部保持同语义。

日期用 `datetime.date` 计算，字符串只做输入输出：
- 日期 "YYYY-MM-DD"
- 时刻 "HH:MM"，一天按 0..1440 分钟
"""

from __future__ import annotations

from datetime import date, timedelta

DAY_MINUTES = 1440


def parse_date(s: str) -> date:
    y, m, d = (int(x) for x in s.split("-"))
    return date(y, m, d)


def fmt_date(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}-{d.day:02d}"


def add_days(s: str, n: int) -> str:
    return fmt_date(parse_date(s) + timedelta(days=n))


def weekday_of(s: str) -> int:
    """周一=1 … 周日=7。"""

    return parse_date(s).isoweekday()


def to_min(t: str) -> int:
    h, m = (int(x) for x in t.split(":"))
    return h * 60 + m


def to_time(m: int) -> str:
    c = max(0, min(DAY_MINUTES, m))
    return f"{c // 60:02d}:{c % 60:02d}"


def resolve_week(d: str, term_start: str) -> int:
    """日期落在第几教学周（term_start 是第 1 周周一）。"""

    return (parse_date(d) - parse_date(term_start)).days // 7 + 1


def date_of_week(term_start: str, week: int, weekday: int) -> str:
    return add_days(term_start, (week - 1) * 7 + (weekday - 1))


def parity_ok(parity: str, week: int) -> bool:
    if parity == "all":
        return True
    if parity == "odd":
        return week % 2 == 1
    return week % 2 == 0


def merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """合并重叠或相接的区间。"""

    ordered = sorted(intervals, key=lambda x: x[0])
    out: list[tuple[int, int]] = []
    for cur in ordered:
        if out and cur[0] <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], cur[1]))
        else:
            out.append(cur)
    return out


def subtract_intervals(
    window: list[tuple[int, int]], busy: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """从窗口里挖掉 busy，得到空档。"""

    cur = list(window)
    for bs, be in merge_intervals(busy):
        nxt: list[tuple[int, int]] = []
        for ws, we in cur:
            if be <= ws or bs >= we:
                nxt.append((ws, we))
                continue
            if bs > ws:
                nxt.append((ws, bs))
            if be < we:
                nxt.append((be, we))
        cur = nxt
    return [(s, e) for s, e in cur if e > s]


def is_real_date(s: str) -> bool:
    """`2026-13-40` 也符合正则，必须回读校验。"""

    if len(s) != 10 or s[4] != "-" or s[7] != "-":
        return False
    try:
        y, m, d = (int(x) for x in s.split("-"))
        date(y, m, d)
    except (ValueError, TypeError):
        return False
    return True


def hhmm_ok(s: str) -> bool:
    """HH:MM 的严格格式（00:00–23:59），与后端 TIME_RE 一致。"""

    if len(s) != 5 or s[2] != ":":
        return False
    hh, mm = s[:2], s[3:]
    if not (hh.isdigit() and mm.isdigit()):
        return False
    return 0 <= int(hh) <= 23 and 0 <= int(mm) <= 59
