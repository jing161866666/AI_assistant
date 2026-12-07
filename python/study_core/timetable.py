"""课表识别与导入：文字 → 课程行（模型判断，代码校验），再写进 schedule。

对应 TS 的 `src/course/timetable.ts` 与 `apply.ts` 的一部分：
- 节次 → 时间用 class_slot（先验知识），不让模型自己编时间；
- 周几/时间格式/去重由代码校验；
- 导入时按「同标题 + 周几 + 开始时间」跳过已存在的行。
"""

from __future__ import annotations

import json
import re
import time

from .timeutil import add_days, to_min

TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

TIMETABLE_SYSTEM = """你是教务课表解析器。把课表文本转成结构化课程列表，只输出 JSON。

规则：
1. 一门课一周上两次就输出两条（weekday、start、end 不同）。
2. weekday 用 1–7 表示周一到周日。
3. 时间用 24 小时制 HH:MM；课表只写节次时，用【教务作息】换算成起止时间。
4. title 用课表上的课程全名（保留括号、罗马数字），不要自己改写、不要翻译。
5. location 原文照抄；没有就填 null。
6. 不要输出作息表、表头、星期、注意字样这些非课程行。
7. 看不准的行宁可不输出，也不要编。

输出：{"courses":[{"title":"大学物理(B)II","weekday":1,"start":"09:50","end":"11:25","location":"教四-202"}]}"""


def class_slots(store) -> list[dict]:
    return [
        {"period": int(r["period"]), "start": r["start_time"], "end": r["end_time"]}
        for r in store.q("SELECT * FROM class_slot ORDER BY period")
    ]


def normalize_rows(courses: list[dict]) -> tuple[list[dict], list[dict]]:
    rows: list[dict] = []
    dropped: list[dict] = []
    seen: set[tuple[str, int, str]] = set()
    for c in courses:
        title = str(c.get("title") or "").strip()
        weekday = c.get("weekday")
        start = str(c.get("start") or "")
        end = str(c.get("end") or "")
        if not title:
            dropped.append({"reason": "缺课程名", "raw": c})
            continue
        if not isinstance(weekday, int) or not (1 <= weekday <= 7):
            dropped.append({"reason": f"周几越界：{weekday}", "raw": c})
            continue
        if not TIME_RE.match(start) or not TIME_RE.match(end) or to_min(end) <= to_min(start):
            dropped.append({"reason": f"时间不合法：{start}-{end}", "raw": c})
            continue
        key = (title, weekday, start)
        if key in seen:
            dropped.append({"reason": "重复行", "raw": c})
            continue
        seen.add(key)
        rows.append(
            {
                "title": title,
                "weekday": weekday,
                "start": start,
                "end": end,
                "location": (str(c.get("location")).strip() or None) if c.get("location") else None,
            }
        )
    return rows, dropped


def parse_timetable(client, store, text: str) -> dict:
    """把课表文本交给模型解析，再用代码校验。"""

    t0 = time.time()
    slots = class_slots(store)
    slot_text = (
        "\n".join(f"第 {s['period']} 节 {s['start']}-{s['end']}" for s in slots)
        if slots
        else "（教务作息表未导入：如果课表只写了节次，请按 45 分钟一节从 08:00 起推算，并在 reason 里说明）"
    )
    cfg = client.config("extract")
    raw = client.chat(
        "extract",
        [
            {"role": "system", "content": TIMETABLE_SYSTEM},
            {
                "role": "user",
                "content": f"【教务作息】\n{slot_text}\n\n【课表文本】\n{text[:12000]}",
            },
        ],
        max_tokens=2000,
        temperature=0,
        json_mode=True,
    )
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = {}
    courses = parsed.get("courses") if isinstance(parsed, dict) else None
    rows, dropped = normalize_rows(courses if isinstance(courses, list) else [])
    return {
        "rows": rows,
        "dropped": dropped,
        "model": cfg.model,
        "ms": int((time.time() - t0) * 1000),
    }


def apply_timetable(
    store,
    rows: list[dict],
    *,
    week_start: int = 1,
    week_end: int | None = None,
    term=None,
) -> dict:
    """把课程行写成每周重复的 schedule；重复行跳过，不覆盖用户手改的。"""

    from .repo_term import active_term
    from .repo_schedule import insert_schedule

    term = term or active_term(store)
    last_week = term.total_weeks if week_end is None else int(week_end)
    if not 1 <= week_start <= last_week <= term.total_weeks:
        raise ValueError(f"周次必须满足 1 ≤ 起始周 ≤ 结束周 ≤ {term.total_weeks}")
    existing = store.q("SELECT title, weekday, start_time FROM schedule WHERE recurring=1")
    seen = {(r["title"], r["weekday"], r["start_time"]) for r in existing}
    written = 0
    skipped = []
    for row in rows:
        title = str(row.get("title") or "").strip()
        start, end = str(row.get("start") or ""), str(row.get("end") or "")
        key = (title, row.get("weekday"), start)
        try:
            if not TIME_RE.fullmatch(start) or not TIME_RE.fullmatch(end) or to_min(end) <= to_min(start):
                raise ValueError("课程结束时间必须晚于开始时间（HH:MM）")
            if key in seen:
                raise ValueError("已存在同标题同时间的重复日程")
            insert_schedule(store, title=title, type="course", category="academic", source="uploaded",
                            weekday=row.get("weekday"), start_time=start, end_time=end,
                            location=row.get("location"), recurring=True, week_start=week_start,
                            week_end=last_week, flexibility=0, locked=False)
        except ValueError as exc:
            skipped.append({**row, "reason": str(exc)})
            continue
        seen.add(key)
        written += 1
    store.event("timetable_imported", payload={"written": written, "skipped": len(skipped)})
    return {"written": written, "skipped": skipped}


def rows_to_week_dates(term, week: int) -> tuple[str, str]:
    from .timeutil import date_of_week

    return date_of_week(term.start_date, week, 1), date_of_week(term.start_date, week, 7)
