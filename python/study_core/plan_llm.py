"""模型排期：让 extract 模型出方案，代码做硬约束校验（撞课/超上限/重叠一律丢回）。

对应 TS 的 `src/schedule/plan-llm.ts`：提示词一致，校验复用 `planning.validate_proposal`
（那份实现早已对齐官方硬约束）。模型失败时**不冒充规则版**，由调用方标记 failed。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .db import Store
from .planning import (
    ProposalOptions,
    class_minutes_on,
    is_lab_course,
    is_pe_course,
    prefer_window_label,
    prefer_window_range,
    validate_proposal,
)
from .repo_habit import list_habits
from .repo_schedule import list_capacity, list_exceptions, list_preferences, list_schedules
from .repo_term import active_term, teaching_days
from .repo_todo import list_todos
from .schedule import expand_occurrences, free_slots, list_quiet_windows, read_study_limits
from .timeutil import add_days, to_min

SYSTEM = """你在给一个大学生排本周的学习日程。只输出 JSON。

硬约束（违反任何一条都算失败）：
1. 只能排在给你的【空闲时段】里，绝不能和课程/睡眠重叠。
2. 单块时长在 minChunk~maxChunk 之间；**每天的上课时间也算学习时间**（体育课除外），
   也就是「上课分钟 + 当天所有自习块分钟」不能超过 perDayMinutes。
3. 同一天的块之间不能重叠。
4. 优先排在【偏好时段】里（用户自己说的"这个点我想学什么"最可信）。
5. **每块必须写清学科名**：task 以课程全名开头，写成「学科名：具体内容」
   （如「数据结构：第 10 章 3.1-3.5 题」）。**禁止只写章节号/题号**。
6. **预习/复习的时机是硬约束，不许反着排**：
   - 课前只能预习（kind=preview），块必须在这门课**开始之前结束**；
   - 课后只能复习（kind=review），块必须在这门课**结束之后开始**；
   - **禁止课前复习、禁止课后预习课上内容**；
   - 当天没有这门课的日子不排 review（隔天补的复习欠账除外）。
7. 有课的日子：课前空档排预习，课后空档排复习；没课的日子排作业/网课（practice / netcourse）。
8. **实验数据处理**（task 写「学科名：实验数据处理」）：必须排在**实验课结束之后**
   （当天实验结束后的空档，或更晚的日子）；绝不许排在实验开始前，也不许与实验重叠。
9. 按【投入占比】分配时长：占比高的课多排，占比 0 的课（水课）一块都不排。
10. 有网课资源（netcourse）的科目，没课日优先排 kind=netcourse。
11. **必须排满（允许 ±60 分钟）**：每天自习块的总分钟数目标是
    perDayMinutes − 当天上课分钟（体育除外），差 60 分钟以内都算合格；
    但**别一天只排 2 块 60 分钟就停**——剩余空档还够就继续排。一周内每门
    "有课或有投入占比"的科目至少覆盖一次。
12. 每块必须写清三件事：
    - task：学科名 + 学什么（章节号/题型/题号范围，如「数据结构：第 10 章 3.1-3.5 题」），
      **一句话，≤30 字**，别写成段落；
    - source_kind：材料从哪来 —— existing（画像里已有的网课/教辅）/ ai_generated（让 AI 出题）/
      reference_book（建议某本参考书）/ none；
    - source_ref：具体名字与位置（如"CS50 第 3 讲""清华大学物理题库 第 10 章"）。
    画像里有现成材料就用 existing；没有就自己给建议（ai_generated 或 reference_book），
    并在 reason 里说明"这份是我建议的，你还没上传"。
13. **不要一天排两块一样的复习**：复习最多占当天一半时间，
    剩下的给做题、看网课、写代码。
14. **【不能学习的时段】一块都不许排**：用户明确说了那段时间不想学（午休、晚饭、通勤、洗漱）。
    这些时段已经从【空闲时段】里扣掉了；你如果仍把块放进去，代码会拒收并回你原因。
    与其挤进这些时段，不如当天少排一块，并在 reason 里写"剩下的时间属于休息"。
15. **【未完成 Todo】必须优先安排**：按截止日从早到晚处理。
    - **Todo 优先于一切预习/复习/网课**：当天时间不够时先砍 preview/review/netcourse 块，
      不许为了排预习复习把 Todo 挤掉；每个 Todo 都要在截止日前排够预计耗时。
    - 每块必须带 todo_id（就是清单里的 #编号，如 #2）。不是 Todo 的块写 null。
    - **截止日之前必须完成**：所有相关块的 date 必须**严格早于** due_date；
      排在截止日当天算违约，代码会拒收。
    - **必须放进"期望时段"**：清单里写了「期望时段 晚上 18:00-24:00」就只能在 18 点后开始；
      写「上午」就只能 06:00-12:00 内。代码会按区间拒收，不要试探。
    - 预计耗时超过单块上限时**自己拆成相邻两块**（如 90 分钟 → 45+45），
      不要写一块超长块（代码虽然会帮你切，但你自己排更可控）。
    - 截止前可用空档不够时，宁可少排并在 reason 里写清「差 X 分钟，建议提前开始或改截止日」，
      也不许排到截止日当天或期望时段之外。
    - Todo 全部排完后，剩余空档再按投入占比安排预习/复习/做题/网课。

输出格式：
{"plan":[{"date":"2026-10-28","start":"19:00","end":"20:00","course_code":"DS","kind":"practice","todo_id":2,"task":"数据结构：第 8 章 8.1-8.3 题","reason":"任务 #2 截止 10-30，期望晚上；今天 19-20 有空档"}]}
task 必须带学科名，并具体到学什么（章节/题型），不要只写"学习"或只写"第 10 章"。"""


def _resources(store: Store) -> list[dict]:
    return [
        dict(r)
        for r in store.q(
            """SELECT course_code, kind, title, local_status, progress FROM course_resource
               ORDER BY course_code IS NULL, course_code, kind"""
        )
    ]


def build_plan_context(
    store: Store,
    *,
    start: str,
    end: str,
    per_day_minutes: int,
    profile_text: str,
    min_chunk: int,
    max_chunk: int,
    today: str,
) -> dict[str, Any]:
    term = active_term(store)
    occs = expand_occurrences(
        term, list_schedules(store), list_exceptions(store), teaching_days(store, start, end), start=start, end=end
    )
    lines = [
        f"排期区间：{start} ~ {end}；每天最多 {per_day_minutes} 分钟"
        f"（**上课时间也算进这 {per_day_minutes} 分钟，体育课除外**）；"
        f"单块 {min_chunk}~{max_chunk} 分钟。",
        "",
        "注意：预习只能排在当天那门课开始之前，复习只能排在当天那门课结束之后；",
        "实验数据处理只能排在实验课结束之后；每块 task 必须带学科名。",
        "",
        "【学生画像（习惯/进度/资源）】",
        profile_text[:2600],
    ]

    res = _resources(store)
    if res:
        label = {"netcourse": "网课", "guidebook": "教辅", "textbook": "教材", "other": "其它"}
        lines += ["", "【可用学习材料（source_kind=existing 只能用这里的）】"]
        for r in res:
            state = (
                "⚠缺文件（不能当已有材料用）"
                if r["local_status"] == "missing"
                else "已上传"
                if r["local_status"] == "uploaded"
                else "可用"
                if r["local_status"] == "available"
                else "状态未知"
            )
            code = f"（{r['course_code']}）" if r["course_code"] else "（通识）"
            progress = f" · 进度 {round((r['progress'] or 0) * 100)}%" if r["progress"] is not None else ""
            lines.append(f"- [{label.get(r['kind'], r['kind'])}] {r['title']}{code} · {state}{progress}")
    else:
        lines += ["", "【可用学习材料】暂无（没有网课/教辅登记）→ 只能用 source_kind=ai_generated 或 reference_book"]

    todos = list_todos(store)
    if todos:
        lines += ["", f"【未完成 Todo（共 {len(todos)} 条，按截止日从早到晚；必须优先排）】"]
        for t in todos[:20]:
            prefer = f" · 期望时段 {prefer_window_label(t.prefer_window)}" if t.prefer_window != "any" else ""
            late = "（已过期）" if t.due_date < today else ""
            course = f"[{t.course_code}] " if t.course_code else ""
            detail = f"（{t.detail[:40]}）" if t.detail else ""
            lines.append(f"- [#{t.id}] {t.due_date} 截止{prefer} · 预计 {t.est_minutes} 分钟{late} · {course}{t.title}{detail}")
        if len(todos) > 20:
            lines.append(f"（只列出最近 20 条，其余 {len(todos) - 20} 条未展示）")

        avail = []
        for t in todos[:20]:
            rng = prefer_window_range(t.prefer_window)
            free = 0
            d = start
            while d <= end and d < t.due_date:
                for slot in free_slots(occs, d, list_preferences(store), min_minutes=min_chunk):
                    if slot.penalty != 0:
                        continue
                    a = max(to_min(slot.start), rng[0] if rng else 0)
                    b = min(to_min(slot.end), rng[1] if rng else 24 * 60)
                    if b > a:
                        free += b - a
                d = add_days(d, 1)
            short = " ⚠ 排不下：建议提前开始或缩小任务，不许排到截止日当天" if free < t.est_minutes else ""
            avail.append(
                f"- #{t.id} {t.title}：截止 {t.due_date}，期望 {prefer_window_label(t.prefer_window)}；"
                f"截止前可用 {free} 分钟 / 需要 {t.est_minutes} 分钟{short}"
            )
        lines += ["", "【截止前可用空档（代码计算，按这个判断能不能按时完成）】", *avail]
    else:
        lines += ["", "【未完成 Todo】暂无"]

    quiet = list_quiet_windows(list_preferences(store))
    if quiet:
        lines += ["", "【不能学习的时段（用户明确说了，绝对不许排）】"]
        wd = ["一", "二", "三", "四", "五", "六", "日"]
        for q in quiet:
            f = wd[q.weekday - 1]
            to_wd = q.weekday_to or q.weekday
            t = wd[to_wd - 1]
            span = f"周{f}" if q.weekday == to_wd else f"周{f}~周{t}"
            lines.append(f"- {span} {q.label}")

    lines += ["", "【每天的空闲时段】"]
    days: list[str] = []
    d = start
    while d <= end:
        days.append(d)
        free = [
            f"{s.start}-{s.end}"
            for s in free_slots(occs, d, list_preferences(store), min_minutes=min_chunk)
            if s.penalty == 0
        ]
        classes = [
            f"{o.start}-{o.end} {o.title}"
            + ("（实验）" if is_lab_course(o.title) else "")
            + ("（体育，不计学习时长）" if is_pe_course(o.title) else "")
            for o in occs
            if o.date == d and o.category == "academic"
        ]
        lines.append(
            f"{d}：{'有课（' + '；'.join(classes) + '）' if classes else '没课'}；"
            f"上课已占 {class_minutes_on(occs, d)} 分钟（计入学习时长，今天还需自习 "
            f"{max(0, per_day_minutes - class_minutes_on(occs, d))} 分钟）；"
            f"空档 {'、'.join(free) if free else '无'}"
        )
        d = add_days(d, 1)
    return {"text": "\n".join(lines), "days": days, "todoCount": len(todos)}


def propose_plan(
    client,
    store: Store,
    *,
    start: str,
    end: str,
    per_day_minutes: int,
    profile_text: str,
    min_chunk: int = 25,
    max_chunk: int = 60,
    today: str,
) -> dict[str, Any]:
    """返回 {ok, blocks, dropped, todoShortfall, model, ms, todoCount}。"""

    t0 = time.time()
    ctx = build_plan_context(
        store,
        start=start,
        end=end,
        per_day_minutes=per_day_minutes,
        profile_text=profile_text,
        min_chunk=min_chunk,
        max_chunk=max_chunk,
        today=today,
    )
    cfg = client.config("extract")
    raw = client.chat(
        "extract",
        [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": ctx["text"]},
        ],
        # 一周 14+ 块时 2000 token 会把 JSON 截断（实测 12 月第 2 周直接解析失败）
        max_tokens=4000,
        temperature=0,
        json_mode=True,
    )
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"模型输出不是合法 JSON（可能被截断，{len(raw)} 字符）") from e
    items = data.get("plan") if isinstance(data, dict) else None
    if not items:
        raise ValueError("模型没有给出任何可排的块")

    from .models import ProposedBlock

    proposal: list[ProposedBlock] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        proposal.append(
            ProposedBlock(
                date=str(item.get("date") or ""),
                start=str(item.get("start") or ""),
                end=str(item.get("end") or ""),
                task=str(item.get("task") or ""),
                course_code=(str(item["course_code"]).upper() if item.get("course_code") else None),
                kind=str(item.get("kind") or "study"),
                source_kind=str(item.get("source_kind") or "none"),
                source_ref=str(item.get("source_ref") or ""),
                reason=str(item.get("reason") or ""),
                todo_id=int(item["todo_id"]) if item.get("todo_id") is not None else None,
            )
        )

    term = active_term(store)
    occs = expand_occurrences(
        term, list_schedules(store), list_exceptions(store), teaching_days(store, start, end), start=start, end=end
    )
    limits = read_study_limits(list_capacity(store))
    result = validate_proposal(
        proposal,
        opts=ProposalOptions(
            start=start,
            end=end,
            per_day_minutes=per_day_minutes,
            min_chunk=min_chunk,
            max_chunk=max_chunk,
            tolerance=5,
        ),
        occs=occs,
        todos=list_todos(store),
        prefs=list_preferences(store),
        resource_titles=[r["title"] for r in _resources(store)],
    )
    return {
        "ok": len(result.accepted) > 0,
        "blocks": result.accepted,
        "dropped": result.rejected,
        "todoShortfall": result.todo_shortfall,
        "model": cfg.model,
        "ms": int((time.time() - t0) * 1000),
        "todoCount": ctx["todoCount"],
    }
