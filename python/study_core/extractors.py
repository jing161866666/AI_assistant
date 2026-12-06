"""从文字/截图里抽 Todo 与习惯（模型判断，代码校验与落库）。

对应 TS 的 `src/memory/todo.ts` 的 extractTodoDrafts 与 `src/memory/habit-extract.ts` 的抽取部分。
"""

from __future__ import annotations

import json
import re
import time

from .timeutil import is_real_date

# ───────────────────────── Todo 抽取 ─────────────────────────

TODO_EXTRACT_SYSTEM = """你在把一张任务截图/一段任务文字整理成 Todo 草稿。只输出 JSON。

规则：
1. 一个独立任务一条，不要把同一任务的子步骤拆成多条。
2. title 用原文里的任务名（如「实验报告」「第 5 章习题」），≤40 字。
3. detail 抄写原文里的**具体要求**（提交格式、字数、页码、题目范围等），不要自己补充；
   没有明确要求就给 null。
4. due_date 只在原文明确写了日期/时间时填，格式 YYYY-MM-DD。
   相对日期（今天/明天/下周三/本周五）按下面给的「今天」换算。
   **原文没写截止时间、或写得含糊（如「尽快」），一律给 null，禁止猜。**
5. course 只在原文明确出现课程名时填课程名，否则 null。
6. 不要输出预计耗时——那是用户自己填的。
7. 一条任务都认不出就返回 {"todos":[]}。

输出格式：
{"todos":[{"title":"第5章习题","detail":"3.1-3.5 题，周三前交","due_date":"2026-12-03","course":"数据结构"}]}"""


def extract_todo_drafts(client, text: str, today: str) -> dict:
    body = text.strip()[:6000]
    cfg = client.config("extract")
    if not body:
        return {"todos": [], "model": cfg.model, "ms": 0}
    t0 = time.time()
    raw = client.chat(
        "extract",
        [
            {"role": "system", "content": TODO_EXTRACT_SYSTEM},
            {"role": "user", "content": f"今天：{today}\n\n任务材料：\n{body}"},
        ],
        max_tokens=1200,
        temperature=0,
        json_mode=True,
    )
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = {}
    items = parsed.get("todos") if isinstance(parsed, dict) else None
    out = []
    for t in items if isinstance(items, list) else []:
        if not isinstance(t, dict):
            continue
        title = str(t.get("title") or "").strip()
        if not title:
            continue
        due = t.get("due_date")
        due = str(due) if due and is_real_date(str(due)) else None
        detail = (str(t.get("detail")).strip() or None) if t.get("detail") else None
        course = (str(t.get("course")).strip() or None) if t.get("course") else None
        out.append({"title": title, "detail": detail, "due_date": due, "course": course})
    return {"todos": out, "model": cfg.model, "ms": int((time.time() - t0) * 1000)}


def resolve_course_by_name(store, name: str | None) -> str | None:
    want = (name or "").strip().lower()
    if not want:
        return None
    for r in store.q("SELECT course_code, course_name FROM subject"):
        if r["course_name"].strip().lower() == want:
            return r["course_code"].upper()
    for r in store.q("SELECT course_code, course_name FROM subject"):
        if want in r["course_name"].strip().lower():
            return r["course_code"].upper()
    return None


# ───────────────────────── 习惯抽取 ─────────────────────────

HABIT_DIMENSIONS = (
    "learn_method",
    "code_naming",
    "notation",
    "study_time",
    "error_pattern",
    "planning",
    "help_seeking",
    "attention",
    "study_window",
    "investment",
    "resource",
)

LEARN_METHODS = (
    "中文速成网课",
    "中文详细网课",
    "CS英文网课",
    "自学",
    "看参考书",
    "做题",
)

HABIT_EXTRACT_SYSTEM = """你在观察一个学生的学习痕迹，抽取**稳定可复用的习惯**。只输出 JSON。

维度白名单（只能用这些）：
- learn_method  在哪个学习阶段习惯用哪种学习方式。key 形如 "阶段:第11章" 或 "阶段:基础/强化/冲刺"；
                value 只能取：中文速成网课 / 中文详细网课 / CS英文网课 / 自学 / 看参考书 / 做题
- code_naming   代码命名偏好。key 形如 "含义:累加器" / "含义:下标"；value 写他实际用的标识符，如 sum / idx
- notation      做题符号偏好。key 形如 "场景:导数" / "场景:向量"；value 写实际符号，如 y' / dy/dx
- study_time    观测到的时段行为。key 形如 "时段:21-24"；value 写这时间在干什么，如 做题 / 看网课 / 改错
- error_pattern 反复出现的错误。key 形如 "错误:单位遗漏"；value 用 careless / concept / formula / unit / logic 之一
- planning      计划与执行习惯（自由但稳定）
- help_seeking  求助方式偏好（自由但稳定）
- attention     注意力和单次专注时长（自由但稳定）

抽取规则：
1. 只抽**能复用**的偏好，不要抽一次性事实（"这题算错了"不是习惯，"总把 nm 当 m 代入"是习惯）。
2. 每条必须给出 snippet：材料里支撑这条判断的**原始短句，≤80 字，去掉姓名学号**。
3. 拿不准就不抽。宁可 0 条，不要凑数。
4. 同一维度同一含义只输出一次。
5. 如果材料太短、看不出稳定偏好，habits 给空数组且 enough_evidence 为 false。

输出格式：
{"habits":[{"dimension":"code_naming","key":"含义:累加器","value":"sum","snippet":"for(int sum=0;...)"}],"enough_evidence":true}"""


def extract_habits(client, text: str, *, course: str | None = None) -> dict:
    body = text.strip()[:6000]
    cfg = client.config("extract")
    if len(body) < 30:
        return {"habits": [], "enough_evidence": False, "model": cfg.model, "ms": 0}
    t0 = time.time()
    raw = client.chat(
        "extract",
        [
            {"role": "system", "content": HABIT_EXTRACT_SYSTEM},
            {"role": "user", "content": f"材料：\n{body}"},
        ],
        max_tokens=900,
        temperature=0,
        json_mode=True,
    )
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = {}
    items = parsed.get("habits") if isinstance(parsed, dict) else None
    cleaned = []
    for h in items if isinstance(items, list) else []:
        if not isinstance(h, dict):
            continue
        dimension = str(h.get("dimension") or "")
        key = str(h.get("key") or "").strip()
        value = str(h.get("value") or "").strip()
        if dimension not in HABIT_DIMENSIONS or not key or not value:
            continue
        if dimension == "learn_method":
            hit = next((m for m in LEARN_METHODS if m in value), None)
            if hit is None:
                continue
            value = hit
        cleaned.append(
            {
                "dimension": dimension,
                "key": key,
                "value": value,
                "snippet": str(h.get("snippet") or "")[:80],
            }
        )
    return {
        "habits": cleaned,
        "enough_evidence": bool(parsed.get("enough_evidence")) if isinstance(parsed, dict) else False,
        "model": cfg.model,
        "ms": int((time.time() - t0) * 1000),
    }


# ───────────────────────── 偏好时段解析 ─────────────────────────

_WINDOW_RE = re.compile(
    r"(\d{1,2})\s*(?::|点|时)?\s*(\d{2})?\s*[-~到至]\s*(\d{1,2})\s*(?::|点|时)?\s*(\d{2})?"
)


def parse_window_key(key: str) -> tuple[int, int] | None:
    """把「时段:21-24」「21:00-23:00」「21点-23点」统一成分钟区间。"""

    text = str(key or "")
    if ":" in text and not _WINDOW_RE.search(text):
        text = text.split(":", 1)[1]
    elif "：" in text:
        text = text.split("：", 1)[1]
    m = _WINDOW_RE.search(text)
    if not m:
        return None
    h1, m1, h2, m2 = m.group(1), m.group(2), m.group(3), m.group(4)
    start = int(h1) * 60 + int(m1 or 0)
    end = int(h2) * 60 + int(m2 or 0)
    if end <= start:
        return None
    return start, end
