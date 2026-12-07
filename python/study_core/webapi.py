"""Web 兼容接口：让之前的 React 前端直接跑在 Python 后端上。

前端来自 `web/dist`（构建产物），接口按 `web/src/types.ts` 的形状返回：
/api/week、/api/courses、/api/subjects、/api/setup/status、/api/study-limits、
/api/preferences、/api/todos、/api/schedule、/api/plan(+apply)、/api/subjects/ai。

未实现的能力（教材问答、改错、错题解析、课表导入）返回 501 或空数据，
前端对应页签会给出错误提示，不影响日程表主流程。
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import date as date_cls, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import course_match, rag, repo_conversation, router, timetable, tools, vision
from .db import Store, open_store
from .extractors import extract_habits, extract_todo_drafts, parse_window_key, resolve_course_by_name
from .llm import LlmClient, check_env
from .retrieval import open_textbook, retrieve, textbook_info
from .repo_habit import (
    add_manual,
    delete_manual,
    list_habits,
    rebuild_habits,
    record_inferred,
    record_rejected,
)
from .repo_mistake import (
    add_attempt,
    add_mistake,
    delete as delete_mistake,
    get_mistake,
    list_mistakes,
    resolve,
    stats as mistake_stats,
)
from .repo_progress import (
    advance_to,
    clear_chapter_name,
    clear_chapter_progress,
    learned_set,
    max_learned,
    set_chapter_name,
    set_chapter_progress,
)
from .repo_schedule import (
    add_exception,
    add_preference,
    delete_occupiable,
    insert_schedule,
    list_capacity,
    list_exceptions,
    list_occupiable,
    list_preferences,
    list_schedules,
    set_capacity,
    update_schedule,
)
from .repo_subject import get_subject, list_subjects, register_subject, set_active, set_ai_subjects
from .repo_term import active_term, import_calendar, teaching_days
from .repo_todo import create_todo, delete_todo, list_todos, set_done, update_todo
from .planning import ensure_subject_label, fill_plan_gaps, parse_investment, plan_study
from .schedule import (
    busy_intervals_of,
    detect_conflicts,
    expand_occurrences,
    free_slots,
    read_study_limits,
    validate_schedule_values,
)
from .timeutil import add_days, date_of_week, resolve_week, to_min, to_time, weekday_of

WEEKDAY_NAMES = ("一", "二", "三", "四", "五", "六", "日")  # 前端渲染成「周{day.weekday}」
CATEGORY_LABEL = {
    "academic": "课程",
    "life": "生活",
    "work": "工作",
    "rest": "休息",
    "plan": "学习计划",
}


def _today() -> str:
    return date_cls.today().isoformat()


def _textbook_meta(textbook_dir: Path | None, file: str | None) -> tuple[int, int, str, bool]:
    """返回 (章节数, 切片数, 版本, 是否就绪)。教材库缺失时全 0 / 未就绪。"""

    if not file or textbook_dir is None:
        return 0, 0, "", False
    path = textbook_dir / file
    if not path.exists():
        return 0, 0, "", False
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        chapters = conn.execute("SELECT COUNT(*) c FROM chapter WHERE chapter_no IS NOT NULL").fetchone()[0]
        chunks = conn.execute("SELECT COUNT(*) c FROM chunk").fetchone()[0]
        row = conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()
        return int(chapters), int(chunks), (row[0] if row else ""), True
    finally:
        conn.close()


def _subject_summaries(store: Store, textbook_dir: Path | None, *, include_archived: bool = False) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for s in list_subjects(store, include_inactive=include_archived):
        chapters, chunks, version, ready = _textbook_meta(textbook_dir, s.textbook_file)
        learned = sorted(learned_set(store, s.course_code))
        top = max_learned(store, s.course_code) or 0
        gaps = [n for n in range(1, top + 1) if n not in set(learned)]
        current = next(
            (
                r["chapter_no"]
                for r in store.subject_db(s.course_code).execute(
                    "SELECT chapter_no FROM chapter_progress WHERE course_code=? AND status='learning'",
                    (s.course_code,),
                ).fetchall()
            ),
            None,
        )
        st = mistake_stats(store, course=s.course_code)
        by_type = [
            {"error_type": r["error_type"] or "unknown", "n": int(r["n"])}
            for r in store.q(
                "SELECT error_type, COUNT(*) n FROM mistake WHERE course_code = ? GROUP BY error_type",
                (s.course_code,),
            )
        ]
        out.append(
            {
                "code": s.course_code,
                "name": s.course_name,
                "active": s.active,
                "textbook_file": s.textbook_file,
                "textbook_ready": ready,
                "chapters": chapters,
                "chunks": chunks,
                "version": version,
                "learner_file": s.learner_file,
                "note": None,
                "ai_enabled": s.ai_enabled,
                "progress": {
                    "maxChapterNo": top or None,
                    "learned": learned,
                    "learnedCount": len(learned),
                    "gaps": gaps,
                    "current": current,
                },
                "mistakes": {
                    "total": st["total"],
                    "unresolved": st["unresolved"],
                    "byErrorType": by_type,
                },
                "habits": len(list_habits(store, course=s.course_code)),
            }
        )
    return out


def _course_infos(store: Store, textbook_dir: Path | None) -> list[dict[str, Any]]:
    infos = []
    for s in _subject_summaries(store, textbook_dir):
        infos.append(
            {
                "code": s["code"],
                "name": s["name"],
                "file": s["textbook_file"],
                "chapters": s["chapters"],
                "textbookReady": s["textbook_ready"],
                "active": s["active"],
                "aiEnabled": s["ai_enabled"],
            }
        )
    return infos


def _block_json(row, occ) -> dict[str, Any]:
    return {
        "id": occ.schedule_id,
        "title": occ.title,
        "start": occ.start,
        "end": occ.end,
        "category": occ.category,
        "intent": occ.intent,
        "flexibility": row.flexibility if row is not None else occ.flexibility,
        "recurring": int(row.recurring) if row is not None else None,
        "weekday_no": row.weekday if row is not None else None,
        "date": row.date if row is not None else None,
        "week_start": row.week_start if row is not None else None,
        "week_end": row.week_end if row is not None else None,
        "week_parity": row.week_parity if row is not None else None,
        "location": row.location if row is not None else None,
        "source": row.source if row is not None else None,
        "locked": int(row.locked) if row is not None else None,
        "fromException": occ.from_exception,
        "fromMakeup": occ.from_makeup,
    }


def build_week(store: Store, week: int | None = None) -> dict[str, Any]:
    term = active_term(store)
    today = _today()
    current_week = resolve_week(today, term.start_date)
    w = current_week
    if week is not None:
        w = int(week)
    if w < 1:
        w = 1
    if w > term.total_weeks:
        w = term.total_weeks
    start = date_of_week(term.start_date, w, 1)
    end = date_of_week(term.start_date, w, 7)

    rows = list_schedules(store)
    by_id = {r.id: r for r in rows}
    from .schedule import expand_occurrences

    occs = expand_occurrences(
        term, rows, list_exceptions(store), teaching_days(store, start, end), start=start, end=end
    )
    teaching = {t.date: {"kind": t.kind, "note": t.note} for t in teaching_days(store, start, end)}
    events = store.q(
        "SELECT * FROM term_event WHERE end_date >= ? AND start_date <= ? ORDER BY start_date",
        (start, end),
    )
    prefs = list_preferences(store)

    days: list[dict[str, Any]] = []
    d = start
    while d <= end:
        day_occs = [o for o in occs if o.date == d]
        days.append(
            {
                "date": d,
                "weekday": WEEKDAY_NAMES[weekday_of(d) - 1],
                "week": resolve_week(d, term.start_date),
                "blocks": [_block_json(by_id.get(o.schedule_id), o) for o in day_occs],
                "free": [
                    {
                        "start": s.start,
                        "end": s.end,
                        "minutes": s.minutes,
                        "warning": s.reason if s.penalty > 0 else None,
                    }
                    for s in free_slots(occs, d, prefs)
                ],
                "teaching": teaching.get(d),
                "events": [
                    {"name": e["name"] or e["kind"], "kind": e["kind"]}
                    for e in events
                    if e["start_date"] <= d <= e["end_date"]
                ],
            }
        )
        d = add_days(d, 1)

    course_map: dict[str, int] = {}
    for o in occs:
        if o.category == "academic":
            course_map[o.title] = course_map.get(o.title, 0) + 1
    return {
        "term": {"name": term.name, "start_date": term.start_date, "total_weeks": term.total_weeks},
        "week": w,
        "from": start,
        "to": end,
        "today": today,
        "days": days,
        "context": {
            "today": today,
            "currentWeek": current_week,
            "courses": [{"title": t, "count": c} for t, c in sorted(course_map.items(), key=lambda x: -x[1])],
            "preferences": [
                {
                    "weekday_from": p.weekday_from,
                    "weekday_to": p.weekday_to,
                    "start_time": p.start_time,
                    "end_time": p.end_time,
                    "mode": p.mode,
                    "strength": p.strength,
                    "reason": p.reason,
                }
                for p in prefs
            ],
            "capacities": [
                {
                    "period": c.period,
                    "metric": c.metric,
                    "min_value": c.min_value,
                    "max_value": c.max_value,
                    "note": c.note,
                }
                for c in list_capacity(store)
            ],
        },
    }


def _todo_json(r) -> dict[str, Any]:
    return {
        "id": r.id,
        "course_code": r.course_code,
        "title": r.title,
        "detail": r.detail,
        "due_date": r.due_date,
        "est_minutes": r.est_minutes,
        "prefer_window": r.prefer_window,
        "done": 1 if r.done else 0,
        "done_at": None,
        "source": r.source,
        "artifact_id": None,
        "created_at": "",
        "updated_at": "",
    }


def create_web_app(
    store: Store,
    *,
    web_dist: Path | None = None,
    textbook_dir: Path | None = None,
    client: LlmClient | None = None,
) -> FastAPI:
    app = FastAPI(title="AI 学习伙伴 · Python", version="0.4.0")
    llm = client if client is not None else LlmClient()
    course_match.set_model_client(llm)

    # ── 静态前端（SPA 兜底放最后注册，避免吞掉 /api/*） ──
    has_spa = web_dist is not None and (web_dist / "index.html").exists()
    if has_spa:
        assets = web_dist / "assets"  # type: ignore[operator]
        if assets.exists():
            app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

    def fail(msg: str, code: int = 400) -> HTTPException:
        return HTTPException(status_code=code, detail=msg)

    # ── 基础 ────────────────────────────────────────────
    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "db": store.path,
            "tables": len(store.q("SELECT name FROM sqlite_master WHERE type='table'")),
            "llm": check_env(),
        }

    @app.get("/api/setup/status")
    def setup_status() -> dict[str, Any]:
        courses = int(
            store.one("SELECT COUNT(*) c FROM schedule WHERE category='academic' OR type='course'")["c"]
        )
        return {
            "ok": True,
            "needsSetup": courses == 0,
            "scheduleCourses": courses,
            "subjects": int(store.one("SELECT COUNT(*) c FROM subject WHERE active=1")["c"]),
            "textbookDbs": len(list(textbook_dir.glob("*.db"))) if textbook_dir else 0,
            "corpusFolders": [],
        }

    @app.get("/api/week")
    def week(week: int | None = None) -> dict[str, Any]:
        try:
            return build_week(store, week)
        except RuntimeError as e:
            raise fail(str(e), 409) from e

    @app.get("/api/courses")
    def courses(includeArchived: str | None = None) -> dict[str, Any]:
        subs = _subject_summaries(store, textbook_dir, include_archived=includeArchived == "1")
        return {
            "ok": True,
            "defaultCourse": None,
            "courses": [
                {
                    "code": s["code"],
                    "name": s["name"],
                    "file": s["textbook_file"],
                    "chapters": s["chapters"],
                    "textbookReady": s["textbook_ready"],
                    "active": s["active"],
                    "aiEnabled": s["ai_enabled"],
                }
                for s in subs
            ],
            "subjects": subs,
        }

    @app.get("/api/subjects")
    def subjects(includeArchived: str | None = None) -> dict[str, Any]:
        return {
            "ok": True,
            "subjects": _subject_summaries(store, textbook_dir, include_archived=includeArchived == "1"),
        }

    # ── 学习上限（单次学习 / 单次休息） ───────────────────
    @app.get("/api/study-limits")
    def get_limits() -> dict[str, Any]:
        block, brk = read_study_limits(list_capacity(store))
        return {"ok": True, "maxBlockMinutes": block, "maxBreakMinutes": brk}

    @app.put("/api/study-limits")
    async def put_limits(request: Request) -> dict[str, Any]:
        body = await request.json()
        if body.get("maxBlockMinutes") is not None:
            set_capacity(store, "study_block_minutes", int(body["maxBlockMinutes"]))
        if body.get("maxBreakMinutes") is not None:
            set_capacity(store, "break_minutes", int(body["maxBreakMinutes"]))
        return get_limits()

    # ── 偏好时段 ────────────────────────────────────────
    def prefs_json() -> list[dict[str, Any]]:
        return [
            {
                "weekday_from": p.weekday_from,
                "weekday_to": p.weekday_to,
                "start_time": p.start_time,
                "end_time": p.end_time,
                "mode": p.mode,
                "strength": p.strength,
                "reason": p.reason,
            }
            for p in list_preferences(store)
        ]

    @app.get("/api/preferences")
    def get_prefs() -> dict[str, Any]:
        return {"ok": True, "preferences": prefs_json()}

    @app.post("/api/preferences")
    async def post_pref(request: Request) -> dict[str, Any]:
        b = await request.json()
        try:
            pid = add_preference(
                store,
                weekday_from=int(b.get("weekdayFrom", 1)),
                weekday_to=int(b.get("weekdayTo", 7)),
                start_time=b.get("start"),
                end_time=b.get("end"),
                mode=b.get("mode", "avoid"),
                applies_to=b.get("appliesTo", "study"),
                strength=int(b.get("strength", 1)),
                reason=b.get("reason"),
            )
        except ValueError as e:
            raise fail(str(e)) from e
        return {"ok": True, "id": pid, "preferences": prefs_json()}

    @app.delete("/api/preferences/{pref_id}")
    def delete_pref(pref_id: int) -> dict[str, Any]:
        store.x("DELETE FROM time_preference WHERE id = ?", (pref_id,))
        return {"ok": True, "preferences": prefs_json()}

    # ── Todo ───────────────────────────────────────────
    @app.get("/api/todos")
    def todos(course: str | None = None, includeDone: str | None = None) -> dict[str, Any]:
        rows = list_todos(store, course=course, include_done=includeDone == "1")
        all_rows = list_todos(store, include_done=True)
        today = _today()
        return {
            "ok": True,
            "today": today,
            "todos": [_todo_json(t) for t in rows],
            "stats": {
                "total": len(all_rows),
                "unfinished": sum(1 for t in all_rows if not t.done),
                "done": sum(1 for t in all_rows if t.done),
                "overdue": sum(1 for t in all_rows if not t.done and t.due_date < today),
            },
        }

    @app.post("/api/todos")
    async def post_todo(request: Request) -> dict[str, Any]:
        b = await request.json()
        try:
            t = create_todo(
                store,
                title=b.get("title", ""),
                due_date=b.get("dueDate", ""),
                est_minutes=b.get("estMinutes", 0),
                course_code=b.get("course"),
                detail=b.get("detail"),
                prefer_window=b.get("preferWindow", "any"),
                source=b.get("source", "manual"),
            )
        except ValueError as e:
            raise fail(str(e)) from e
        return {"ok": True, "todo": _todo_json(t)}

    @app.patch("/api/todos/{todo_id}")
    async def patch_todo(todo_id: int, request: Request) -> dict[str, Any]:
        b = await request.json()
        patch: dict[str, Any] = {}
        for src, dst in (
            ("title", "title"),
            ("detail", "detail"),
            ("dueDate", "due_date"),
            ("estMinutes", "est_minutes"),
            ("preferWindow", "prefer_window"),
            ("course", "course_code"),
            ("done", "done"),
        ):
            if src in b:
                patch[dst] = b[src]
        try:
            t = update_todo(store, todo_id, **patch)
        except ValueError as e:
            raise fail(str(e)) from e
        return {"ok": True, "todo": _todo_json(t)}

    @app.post("/api/todos/{todo_id}/done")
    async def todo_done(todo_id: int, request: Request) -> dict[str, Any]:
        b = await request.json()
        try:
            t = set_done(store, todo_id, bool(b.get("done", True)))
        except ValueError as e:
            raise fail(str(e)) from e
        return {"ok": True, "todo": _todo_json(t)}

    @app.delete("/api/todos/{todo_id}")
    def todo_delete(todo_id: int) -> dict[str, Any]:
        return {"ok": delete_todo(store, todo_id)}

    # ── 日程写 ──────────────────────────────────────────
    def conflicts_for_row(row) -> list[str]:
        from .schedule import expand_occurrences

        term = active_term(store)
        start, end = row.date or "0000-01-01", row.date or "0000-01-01"
        if row.recurring:
            start = date_of_week(term.start_date, max(1, row.week_start), 1)
            end = date_of_week(term.start_date, min(term.total_weeks, row.week_end), 7)
        occs = expand_occurrences(term, list_schedules(store), list_exceptions(store), teaching_days(store, start, end), start=start, end=end)
        return [c.detail for c in detect_conflicts(occs) if row.id in (c.a, c.b)][:5]

    # ── 清空「可被学习计划占用」的日程（必须放在 /api/schedule/{id} 之前） ──
    @app.get("/api/schedule/occupiable")
    def schedule_occupiable() -> dict[str, Any]:
        rows = list_occupiable(store)
        return {
            "ok": True,
            "count": len(rows),
            "rows": [
                {
                    "id": r.id,
                    "title": r.title,
                    "when": (
                        f"每周{WEEKDAY_NAMES[(r.weekday or 1) - 1]} {r.start_time}–{r.end_time}"
                        if r.recurring and r.weekday
                        else f"{r.date or '（无日期）'} {r.start_time}–{r.end_time}"
                    ),
                    "category": r.category,
                    "source": r.source,
                    "locked": int(r.locked),
                }
                for r in rows
            ],
        }

    @app.delete("/api/schedule/occupiable")
    def schedule_occupiable_clear() -> dict[str, Any]:
        removed = delete_occupiable(store)
        return {
            "ok": True,
            "deleted": len(removed),
            "titles": [r.title for r in removed[:20]],
            "message": (
                "没有「可被学习计划占用」的日程，什么都没删"
                if not removed
                else f"已删除 {len(removed)} 条「可被学习计划占用」的日程"
            ),
        }

    @app.post("/api/schedule")
    async def schedule_create(request: Request) -> dict[str, Any]:
        b = await request.json()
        values = {
            "title": b.get("title", ""),
            "category": b.get("category", "academic"),
            "type": b.get("type", "course"),
            "source": "manual",
            "start_time": b.get("start_time", ""),
            "end_time": b.get("end_time", ""),
            "recurring": bool(b.get("recurring", 0)),
            "weekday": b.get("weekday"),
            "date": b.get("date"),
            "week_start": b.get("week_start", 1),
            "week_end": b.get("week_end", 16),
            "week_parity": b.get("week_parity", "all"),
            "flexibility": b.get("flexibility", 0),
            "location": b.get("location"),
            "intent": b.get("intent"),
            "locked": 1,
        }
        try:
            row = insert_schedule(store, **values)
        except ValueError as e:
            raise fail(str(e)) from e
        return {"ok": True, "id": row.id, "message": "已保存", "conflicts": conflicts_for_row(row)}

    @app.put("/api/schedule/{schedule_id}")
    async def schedule_update(schedule_id: int, request: Request) -> dict[str, Any]:
        b = await request.json()
        patch: dict[str, Any] = {"locked": True}
        for key in (
            "title",
            "category",
            "type",
            "start_time",
            "end_time",
            "weekday",
            "date",
            "week_start",
            "week_end",
            "week_parity",
            "flexibility",
            "location",
            "intent",
        ):
            if key in b:
                patch[key] = b[key]
        if "recurring" in b:
            patch["recurring"] = bool(b["recurring"])
        try:
            row = update_schedule(store, schedule_id, **patch)
        except ValueError as e:
            raise fail(str(e)) from e
        return {"ok": True, "id": row.id, "message": "已保存", "conflicts": conflicts_for_row(row)}

    @app.delete("/api/schedule/{schedule_id}")
    def schedule_delete(schedule_id: int) -> dict[str, Any]:
        store.x("DELETE FROM schedule WHERE id = ?", (schedule_id,))
        return {"ok": True, "message": "已删除"}

    # ── 排期 ───────────────────────────────────────────
    @app.post("/api/plan")
    async def plan(request: Request) -> dict[str, Any]:
        from . import plan_llm

        b = await request.json()
        term = active_term(store)
        w = int(b.get("week", resolve_week(_today(), term.start_date)))
        per_day = int(b.get("perDayMinutes", 120))
        block_cap = int(b.get("maxBlockMinutes") or read_study_limits(list_capacity(store))[0])
        break_cap = int(b.get("maxBreakMinutes") or read_study_limits(list_capacity(store))[1])
        if b.get("maxBlockMinutes") is not None:
            set_capacity(store, "study_block_minutes", block_cap)
        if b.get("maxBreakMinutes") is not None:
            set_capacity(store, "break_minutes", break_cap)
        limits = read_study_limits(list_capacity(store))
        start = date_of_week(term.start_date, w, 1)
        end = date_of_week(term.start_date, w, 7)

        subs = list_subjects(store)
        names = {s.course_code: s.course_name for s in subs}
        weights: list[tuple[str, float]] = []
        for h in list_habits(store, dimensions=["investment"], active_only=True):
            weight = parse_investment(str(h["value"]))
            if weight is not None and h["course_code"]:
                weights.append((h["course_code"], weight))
        invested = {code for code, weight in weights if weight > 0}
        allow_codes = sorted(
            {s.course_code for s in subs if s.textbook_file or s.course_code in invested}
        )
        todo_count = len(list_todos(store))

        def rule_todo_payload():
            from .planning import plan_todos
            occs = expand_occurrences(term, list_schedules(store), list_exceptions(store),
                teaching_days(store, start, end), start=start, end=end)
            result = plan_todos(todos=list_todos(store), occs=occs, prefs=list_preferences(store),
                start=start, end=end, today=_today(), per_day_minutes=per_day,
                max_chunk=block_cap, break_minutes=break_cap,
                now_minutes=datetime.now().hour * 60 + datetime.now().minute if _today() == date_cls.today().isoformat() else 0)
            return {
                "blocks": [{"date": bl.date, "start": bl.start, "end": bl.end, "minutes": bl.minutes,
                            "course_code": bl.course_code, "kind": bl.kind,
                            "label": ensure_subject_label(bl.task, bl.course_code, names), "todo_id": bl.todo_id}
                           for bl in result.accepted],
                "todoShortfall": [{"todo_id": t.todo_id, "title": t.title, "due_date": t.due_date,
                                   "planned": t.planned, "needed": t.needed} for t in result.todo_shortfall],
            }

        if b.get("mode", "llm") == "rule" and todo_count:
            result = rule_todo_payload()
            return {**result, "source": "rule", "todoCount": todo_count,
                    "totalMinutes": sum(bl["minutes"] for bl in result["blocks"]),
                    "perDayMinutes": per_day, "model": None, "dropped": [],
                    "limits": {"maxBlockMinutes": limits[0], "maxBreakMinutes": limits[1]},
                    "hint": "优先安排待办任务；未排满的任务请查看缺口。" if result["todoShortfall"] else None,
                    "preferences": {"windows": [], "weights": []}}

        if b.get("mode", "llm") == "rule":
            blocks = plan_study(
                start=start,
                end=end,
                term=term,
                rows=list_schedules(store),
                exceptions=list_exceptions(store),
                teaching_days=teaching_days(store, start, end),
                prefs=list_preferences(store),
                limits=limits,
                weights=weights,
                names=names,
                courses=allow_codes,
                per_day_minutes=per_day,
                max_block_minutes=block_cap,
                max_break_minutes=break_cap,
            )
            return {
                "blocks": [
                    {
                        "date": bl.date,
                        "start": bl.start,
                        "end": bl.end,
                        "minutes": bl.minutes,
                        "course_code": bl.course_code,
                        "kind": bl.kind,
                        "label": bl.label,
                    }
                    for bl in blocks
                ],
                "totalMinutes": sum(bl.minutes for bl in blocks),
                "perDayMinutes": per_day,
                "limits": {"maxBlockMinutes": limits[0], "maxBreakMinutes": limits[1]},
                "source": "rule",
                "model": None,
                "dropped": [],
                "todoCount": todo_count,
                "todoShortfall": [],
                "hint": None,
                "preferences": {"windows": [], "weights": []},
            }

        # 模型排期：只给"有教材库 或 设了投入占比"的科目排任务
        source = "failed"
        blocks: list[dict[str, Any]] = []
        dropped: list[dict[str, str]] = []
        shortfall: list[dict[str, Any]] = []
        model = None
        hint = None
        llm_error: str | None = None
        if allow_codes or todo_count > 0:
            profile_text = "\n\n---\n\n".join(
                rag.profile_text(store, code) for code in allow_codes
            )[:3000]
            try:
                result = plan_llm.propose_plan(
                    llm,
                    store,
                    start=start,
                    end=end,
                    per_day_minutes=per_day,
                    profile_text=profile_text,
                    min_chunk=25,
                    max_chunk=block_cap,
                    today=_today(),
                )
                model = result["model"]
                todo_count = result["todoCount"]
                shortfall = [
                    {
                        "todo_id": s.todo_id,
                        "title": s.title,
                        "due_date": s.due_date,
                        "planned": s.planned,
                        "needed": s.needed,
                    }
                    for s in result["todoShortfall"]
                ]
                if result["ok"] and result["blocks"]:
                    model_blocks = [
                        {
                            "date": blk.date,
                            "start": blk.start,
                            "end": blk.end,
                            "minutes": blk.minutes,
                            "course_code": blk.course_code,
                            "kind": blk.kind,
                            "label": ensure_subject_label(
                                blk.task or blk.reason or "", blk.course_code, names
                            ),
                            "source_kind": blk.source_kind,
                            "source_ref": blk.source_ref,
                            "todo_id": blk.todo_id,
                        }
                        for blk in result["blocks"]
                    ]
                    # 模型常只排一两块就停：用规则任务把缺口补进剩余空档（±60 分钟容差）
                    plan_occs = expand_occurrences(
                        term,
                        list_schedules(store),
                        list_exceptions(store),
                        teaching_days(store, start, end),
                        start=start,
                        end=end,
                    )
                    filled = fill_plan_gaps(
                        result["blocks"],
                        start=start,
                        end=end,
                        per_day_minutes=per_day,
                        min_chunk=25,
                        max_chunk=block_cap,
                        break_minutes=break_cap,
                        occs=plan_occs,
                        prefs=list_preferences(store),
                        weights=weights,
                        names=names,
                        allow=set(allow_codes),
                    )
                    blocks = model_blocks + [
                        {
                            "date": b.date,
                            "start": b.start,
                            "end": b.end,
                            "minutes": b.minutes,
                            "course_code": b.course_code,
                            "kind": b.kind,
                            "label": ensure_subject_label(b.task, b.course_code, names),
                            "source_kind": b.source_kind,
                            "source_ref": b.source_ref,
                            "todo_id": b.todo_id,
                        }
                        for b in filled
                    ]
                    source = "llm"
                else:
                    source = "failed"
                    blocks = []
                dropped = [
                    {"date": d.block.date, "start": d.block.start, "end": d.block.end, "why": d.why}
                    for d in result["dropped"]
                ]
            except Exception as e:
                source = "failed"
                blocks = []
                llm_error = str(e)
                # 失败兜底使用相同的 Todo 硬约束，不能虚报全部排完。
                if todo_count:
                    fallback = rule_todo_payload()
                    blocks, shortfall = fallback["blocks"], fallback["todoShortfall"]
                else:
                    fallback_blocks = plan_study(start=start, end=end, term=term, rows=list_schedules(store),
                        exceptions=list_exceptions(store), teaching_days=teaching_days(store, start, end),
                        prefs=list_preferences(store), limits=limits, weights=weights, names=names,
                        courses=allow_codes, per_day_minutes=per_day, max_block_minutes=block_cap,
                        max_break_minutes=break_cap)
                    blocks = [{"date": bl.date, "start": bl.start, "end": bl.end, "minutes": bl.minutes,
                               "course_code": bl.course_code, "kind": bl.kind, "label": bl.label}
                              for bl in fallback_blocks]
                if blocks:
                    source = "rule"
                network = any(k in llm_error.lower() for k in ("timeout", "timed out", "connect", "network", "proxy"))
                reason = "模型接口连不上" if network else "AI 排期失败"
                hint = reason + ("，已自动改用规则版。" if blocks else "，已尝试规则排期。") + ("部分待办未排满，请查看缺口。" if shortfall else "")

        else:
            hint = "还没有任何可用教材库或投入占比：先去「科目与进度」加科目/建教材库，或直接建 Todo。"

        if source == "failed":
            occs = expand_occurrences(
                term,
                list_schedules(store),
                list_exceptions(store),
                teaching_days(store, start, end),
                start=start,
                end=end,
            )
            slots = 0
            d = start
            while d <= end:
                slots += sum(
                    1
                    for s in free_slots(occs, d, list_preferences(store), min_minutes=25)
                    if s.penalty == 0
                )
                d = add_days(d, 1)
            if hint is None:
                if llm_error:
                    hint = (
                        f"模型接口连不上（{llm_error[:80]}）。这是网络/代理问题，不是排期逻辑："
                        "检查网络后重试，或先点「规则版」——规则版不依赖模型。"
                    )
                else:
                    hint = (
                        "这一周已经没有可用空档了（被课程和你已保存的学习计划占满）。先删几天已保存的计划，或调小「每天学多少分钟」。"
                        if slots == 0
                        else "模型给出的块都没通过硬约束校验（撞课/超上限/重叠）。点「让 qwen 排一版」重试，或先点「规则版」。"
                    )

        return {
            "blocks": blocks,
            "source": source,
            "hint": hint,
            "model": model,
            "dropped": dropped,
            "todoCount": todo_count,
            "todoShortfall": shortfall,
            "totalMinutes": sum(int(blk["minutes"]) for blk in blocks),
            "perDayMinutes": per_day,
            "limits": {"maxBlockMinutes": limits[0], "maxBreakMinutes": limits[1]},
            "preferences": {"windows": [], "weights": [{"course_code": c, "weight": w} for c, w in weights]},
        }

    @app.post("/api/plan/apply")
    async def plan_apply(request: Request) -> dict[str, Any]:
        b = await request.json()
        raw = b.get("blocks") or []
        if not isinstance(raw, list) or not raw:
            raise fail("没有可保存的建议块")
        if len(raw) > 200:
            raise fail("一次最多保存 200 个块")
        written = 0
        skipped: list[dict[str, Any]] = []
        ids: list[int] = []
        for blk in raw:
            date = str(blk.get("date") or "")
            start_time = str(blk.get("start") or "")
            end_time = str(blk.get("end") or "")
            if not date or not start_time or not end_time:
                skipped.append({"block": blk, "reason": "缺日期或时间"})
                continue
            occs = expand_occurrences(
                active_term(store),
                list_schedules(store),
                list_exceptions(store),
                teaching_days(store, date, date),
                start=date,
                end=date,
            )
            s, e = to_min(start_time), to_min(end_time)
            if any(s < be and e > bs for bs, be in busy_intervals_of(occs, date)):
                skipped.append({"block": blk, "reason": "与已有安排重叠"})
                continue
            # 模型给的 task 是描述性长句，超 40 字只截断不丢块；标题超长不该让整条日程消失
            title = " ".join(str(blk.get("title") or blk.get("label") or "学习计划").split())
            if len(title) > 40:
                title = title[:39] + "…"
            try:
                row = insert_schedule(
                    store,
                    title=title,
                    type="plan",
                    category="plan",
                    source="generated",
                    date=date,
                    recurring=False,
                    start_time=start_time,
                    end_time=end_time,
                    flexibility=2,
                )
            except ValueError as exc:
                # 校验失败是"这一块不合法"，不是服务端崩溃：回报原因，其余块照常写入
                skipped.append({"block": blk, "reason": str(exc)})
                continue
            ids.append(row.id)
            written += 1
        return {
            "ok": True,
            "written": written,
            "skipped": skipped,
            "ids": ids,
            "message": f"已写入 {written} 块" + (f"，跳过 {len(skipped)} 块" if skipped else ""),
        }

    # ── 科目 AI 勾选 ────────────────────────────────────
    @app.get("/api/subjects/ai")
    def ai_list() -> dict[str, Any]:
        rows = store.q(
            """SELECT title, course_code, COUNT(*) n FROM schedule
               WHERE category='academic' GROUP BY title ORDER BY n DESC"""
        )
        subs = {s.course_code: s for s in list_subjects(store, include_inactive=True)}
        courses = []
        for r in rows:
            code = (r["course_code"] or "").upper()
            sub = subs.get(code)
            courses.append(
                {
                    "code": code,
                    "name": r["title"],
                    "periods": int(r["n"]),
                    "registered": sub is not None,
                    "active": bool(sub.active) if sub else False,
                    "ai_enabled": bool(sub.ai_enabled) if sub else False,
                    "textbook_ready": bool(sub and sub.textbook_file),
                }
            )
        return {
            "ok": True,
            "courses": courses,
            "selected": [s.course_code for s in list_subjects(store) if s.ai_enabled],
            "candidates": [
                {"code": s.course_code, "name": s.course_name, "chapters": 0, "textbookReady": bool(s.textbook_file)}
                for s in list_subjects(store)
            ],
        }

    @app.put("/api/subjects/ai")
    async def ai_set(request: Request) -> dict[str, Any]:
        b = await request.json()
        try:
            chosen = set_ai_subjects(store, [str(c) for c in b.get("codes", [])])
        except ValueError as e:
            raise fail(str(e)) from e
        return {"ok": True, "message": f"已勾选 {len(chosen)} 门", "courses": [], "selected": chosen}

    # ── 章节进度（「科目与进度」页） ─────────────────────
    def profile(course: str) -> dict[str, Any]:
        code = registered_course(course)
        learned = sorted(learned_set(store, code))
        top = max_learned(store, code)
        gaps = [n for n in range(1, (top or 0) + 1) if n not in set(learned)] if top else []
        return {
            "ok": True,
            "course": code,
            "courseCode": code,
            "maxChapterNo": top,
            "learned": learned,
            "learnedCount": len(learned),
            "gaps": gaps,
            "guard": "ok" if learned else "no-progress",
            "chapters": [],
            "preferences": prefs_json(),
            "capacities": [
                {"period": c.period, "metric": c.metric, "min_value": c.min_value, "max_value": c.max_value}
                for c in list_capacity(store)
            ],
            "goals": [],
        }

    def library_chapters(course: str) -> list[dict[str, Any]]:
        """教材库里的真实章节 + 用户改名 + 当前进度状态。"""

        code = course.strip().upper()
        sub = next((s for s in list_subjects(store, include_inactive=True) if s.course_code == code), None)
        titles: dict[int, str] = {}
        if sub and sub.textbook_file and textbook_dir:
            path = textbook_dir / sub.textbook_file
            if path.exists():
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                try:
                    for r in conn.execute(
                        "SELECT chapter_no, title FROM chapter WHERE chapter_no IS NOT NULL ORDER BY chapter_no"
                    ):
                        titles.setdefault(int(r[0]), str(r[1]))
                finally:
                    conn.close()
        overrides = {
            int(r["chapter_no"]): str(r["title"])
            for r in store.subject_db(code).execute(
                "SELECT chapter_no, title FROM chapter_name WHERE course_code = ?", (code,)
            ).fetchall()
        }
        status = {
            int(r["chapter_no"]): str(r["status"])
            for r in store.subject_db(code).execute(
                "SELECT chapter_no, status FROM chapter_progress WHERE course_code = ?", (code,)
            ).fetchall()
        }
        if not titles:
            top = max_learned(store, code) or 0
            titles = {n: f"第 {n} 章" for n in range(1, top + 1)}
        return [
            {
                "chapter_no": n,
                "chapter_title": overrides.get(n, title),
                "library_title": title,
                "edited": n in overrides,
                "status": status.get(n, "not_started"),
            }
            for n, title in sorted(titles.items())
        ]

    @app.get("/api/progress")
    def progress_get(course: str) -> dict[str, Any]:
        return profile(course)

    @app.get("/api/progress/chapters")
    def progress_chapters(course: str) -> dict[str, Any]:
        return {"ok": True, "chapters": library_chapters(course)}

    @app.post("/api/progress")
    async def progress_set(request: Request) -> dict[str, Any]:
        b = await request.json()
        code = registered_course(b.get("course", ""))
        no = int(b.get("chapterNo", 0))
        status = b.get("status", "done")
        if not 1 <= no <= 40:
            raise fail("chapterNo 必须是 1-40 的整数")
        try:
            set_chapter_progress(store, code, no, status, title=b.get("chapterTitle"), source="manual", evidence="用户在界面上设置", confidence=1.0)
        except ValueError as e:
            raise fail(str(e)) from e
        return profile(code)

    @app.post("/api/progress/advance")
    async def progress_advance(request: Request) -> dict[str, Any]:
        b = await request.json()
        code = registered_course(b.get("course", ""))
        no = int(b.get("chapterNo", 0))
        if not 1 <= no <= 40:
            raise fail("chapterNo 必须是 1-40 的整数")
        advance_to(store, code, no)
        return profile(code)

    @app.delete("/api/progress")
    def progress_clear(course: str) -> dict[str, Any]:
        clear_chapter_progress(store, course)
        return profile(course)

    @app.put("/api/progress/chapters/{chapter_no}")
    async def rename_chapter(chapter_no: int, request: Request) -> dict[str, Any]:
        b = await request.json()
        code = str(b.get("course", "")).strip().upper()
        try:
            set_chapter_name(store, code, chapter_no, str(b.get("title", "")))
        except ValueError as e:
            raise fail(str(e)) from e
        return {"ok": True, "chapters": library_chapters(code)}

    @app.delete("/api/progress/chapters/{chapter_no}")
    def reset_chapter_name(chapter_no: int, course: str) -> dict[str, Any]:
        code = course.strip().upper()
        clear_chapter_name(store, code, chapter_no)
        return {"ok": True, "chapters": library_chapters(code)}

    # ── 习惯（自述 / 偏好时段 / 投入占比） ─────────────────
    def habits_json(course: str | None) -> list[dict[str, Any]]:
        return [
            {
                "id": h["id"],
                "dimension": h["dimension"],
                "key": h["key"],
                "value": h["value"],
                "course_code": h["course_code"],
                "context": h["context"],
                "confidence": h["confidence"],
                "evidence_count": h["evidence_count"],
                "source": h["source"],
                "status": h["status"],
                "updated_at": h["updated_at"],
            }
            for h in list_habits(store, course=course, manual_only=True)
        ]

    @app.get("/api/habits")
    def habits_all(course: str | None = None) -> dict[str, Any]:
        return {"ok": True, "habits": list_habits(store, course=course, active_only=True)}

    @app.get("/api/habits/manual")
    def habits_manual(course: str | None = None) -> dict[str, Any]:
        return {"ok": True, "habits": habits_json(course)}

    @app.post("/api/habits/manual")
    async def habits_manual_add(request: Request) -> dict[str, Any]:
        b = await request.json()
        try:
            hid = add_manual(
                store,
                dimension=b.get("dimension", ""),
                key=b.get("key", ""),
                value=b.get("value", ""),
                course=b.get("course"),
                context=b.get("context"),
            )
        except ValueError as e:
            raise fail(str(e)) from e
        return {"ok": True, "id": hid, "message": "已记录"}

    @app.delete("/api/habits/manual/{habit_id}")
    def habits_manual_del(habit_id: int, course: str | None = None) -> dict[str, Any]:
        return {"ok": delete_manual(store, habit_id, course)}

    @app.get("/api/habits/windows")
    def habits_windows(course: str | None = None) -> dict[str, Any]:
        rows = list_habits(
            store, course=course, dimensions=["study_window", "study_time"], active_only=True
        )
        out = []
        for r in rows:
            window = parse_window_key(str(r["key"]))
            if not window:
                continue
            out.append(
                {
                    "id": r["id"],
                    "start": to_time(window[0]),
                    "end": to_time(window[1]),
                    "what": r["value"],
                    "course_code": r["course_code"],
                    "source": r["source"],
                }
            )
        out.sort(key=lambda x: x["start"])
        return {"ok": True, "windows": out}

    @app.get("/api/habits/investment")
    def habits_investment() -> dict[str, Any]:
        from .planning import parse_investment

        weights = []
        for h in list_habits(store, dimensions=["investment"], active_only=True):
            w = parse_investment(str(h["value"]))
            if w is not None and h["course_code"]:
                weights.append({"course_code": h["course_code"], "weight": w})
        subs = [
            {
                "code": s.course_code,
                "name": s.course_name,
                "textbook_ready": bool(s.textbook_file),
                "weight": next((w["weight"] for w in weights if w["course_code"] == s.course_code), None),
            }
            for s in list_subjects(store)
        ]
        return {"ok": True, "subjects": subs, "weights": weights}

    @app.put("/api/habits/investment")
    async def habits_investment_set(request: Request) -> dict[str, Any]:
        b = await request.json()
        code = str(b.get("course", "")).strip().upper()
        if not code:
            raise fail("course 必填")
        raw = b.get("weight")
        try:
            num = float(raw)
        except (TypeError, ValueError):
            raise fail("weight 无法解析（给 0-1、0-100 或 高/中/低/水）") from None
        value = min(1.0, num / 100) if num > 1 else num
        add_manual(store, dimension="investment", key=code, value=str(max(0.0, value)), course=code)
        return {"ok": True, "course": code, "weight": value, "message": f"{code} 投入占比 {round(value * 100)}%"}

    @app.get("/api/resources")
    def resources(course: str | None = None) -> dict[str, Any]:
        rows = store.q(
            "SELECT * FROM course_resource" + (" WHERE course_code = ?" if course else "") + " ORDER BY id",
            (course.strip().upper(),) if course else (),
        )
        return {"ok": True, "resources": [dict(r) for r in rows]}

    @app.post("/api/resources")
    async def resource_add(request: Request) -> dict[str, Any]:
        b = await request.json()
        title = str(b.get("title") or "").strip()
        kind = str(b.get("kind") or "").strip()
        if not title or not kind:
            raise fail("资源名称与类型必填")
        rid = store.x(
            """INSERT INTO course_resource (course_code, kind, title, url, local_status, progress, note)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(course_code, kind, title) DO UPDATE SET
                 url = COALESCE(excluded.url, course_resource.url),
                 local_status = excluded.local_status,
                 progress = COALESCE(excluded.progress, course_resource.progress),
                 note = COALESCE(excluded.note, course_resource.note),
                 updated_at = datetime('now')""",
            (
                (b.get("course") or "").strip().upper() or None,
                kind,
                title,
                b.get("url"),
                b.get("local_status") or "unknown",
                b.get("progress"),
                b.get("note"),
            ),
        )
        store.event("resource_added", ref_type="course_resource", ref_id=rid, payload={"title": title})
        return {"ok": True, "id": rid, "message": "已添加"}

    @app.delete("/api/resources/{resource_id}")
    def resource_delete(resource_id: int) -> dict[str, Any]:
        cur = store.conn.execute("DELETE FROM course_resource WHERE id = ?", (resource_id,))
        store.conn.commit()
        return {"ok": bool(cur.rowcount)}

    # ── 错题本（只读 + 标记/重做，解析题仍需模型） ─────────
    def mistake_json(m) -> dict[str, Any]:
        attempts = int(
            store.one("SELECT COUNT(*) c FROM mistake_attempt WHERE mistake_id = ?", (m.id,))["c"]
        )
        last = store.one(
            "SELECT attempted_at FROM mistake_attempt WHERE mistake_id = ? ORDER BY id DESC LIMIT 1",
            (m.id,),
        )
        extra = store.one("SELECT artifact_id, source FROM mistake WHERE id = ?", (m.id,))
        return {
            "id": m.id,
            "title": m.title or "",
            "course_code": m.course_code,
            "source": extra["source"] if extra else None,
            "artifact_id": extra["artifact_id"] if extra else None,
            "raw_text": m.raw_text,
            "my_answer": m.my_answer,
            "correct_answer": m.correct_answer,
            "error_type": m.error_type,
            "error_detail": m.error_detail,
            "kp_codes": ",".join(m.kp_codes or []),
            "resolved": 1 if m.resolved else 0,
            "saved_at": m.saved_at,
            "attempts": attempts,
            "last_attempt_at": last["attempted_at"] if last else None,
        }

    def mistake_stats_json(course: str | None) -> dict[str, Any]:
        st = mistake_stats(store, course=course)
        by_type = [
            {"error_type": r["error_type"] or "unknown", "n": int(r["n"])}
            for r in store.q(
                "SELECT error_type, COUNT(*) n FROM mistake"
                + (" WHERE course_code = ?" if course else "")
                + " GROUP BY error_type",
                (course.strip().upper(),) if course else (),
            )
        ]
        return {**st, "byErrorType": by_type}

    @app.get("/api/mistakes")
    def mistakes(course: str | None = None, unresolved: str | None = None) -> dict[str, Any]:
        rows = list_mistakes(store, course=course, include_resolved=unresolved != "1")
        return {
            "ok": True,
            "course": course,
            "mistakes": [mistake_json(m) for m in rows],
            "stats": mistake_stats_json(course),
        }

    @app.get("/api/mistakes/groups")
    def mistake_groups(unresolved: str | None = None) -> dict[str, Any]:
        names = {s.course_code: s.course_name for s in list_subjects(store)}
        rows = list_mistakes(store, include_resolved=unresolved != "1")
        groups: dict[str, list] = {}
        for m in rows:
            groups.setdefault(m.course_code or "", []).append(m)
        out = [
            {
                "course_code": code or None,
                "course_name": names.get(code, "其他") if code else "其他",
                "stats": mistake_stats_json(code or None),
                "mistakes": [mistake_json(m) for m in items],
            }
            for code, items in sorted(groups.items())
        ]
        return {"ok": True, "groups": out, "total": sum(len(g["mistakes"]) for g in out)}

    @app.post("/api/mistakes/{mistake_id}/attempt")
    async def mistake_attempt(mistake_id: int, request: Request) -> dict[str, Any]:
        b = await request.json()
        if not isinstance(b.get("correct"), bool):
            raise fail("correct 必须为布尔值")
        try:
            add_attempt(store, mistake_id, correct=b["correct"], my_answer=b.get("myAnswer"))
        except ValueError as exc:
            raise fail(str(exc), 404) from exc
        m = get_mistake(store, mistake_id)
        return {"ok": True, "mistake": mistake_json(m), "resolved": bool(m.resolved), "attempts": mistake_json(m)["attempts"]}

    @app.patch("/api/mistakes/{mistake_id}")
    async def mistake_patch(mistake_id: int, request: Request) -> dict[str, Any]:
        b = await request.json()
        if "resolved" in b:
            resolve(store, mistake_id, bool(b["resolved"]))
        m = get_mistake(store, mistake_id)
        return {"ok": True, "mistake": mistake_json(m) if m else None}

    @app.delete("/api/mistakes/{mistake_id}")
    def mistake_delete(mistake_id: int) -> dict[str, Any]:
        return {"ok": delete_mistake(store, mistake_id)}

    # ── 问教材 / 改错（模型链路） ─────────────────────────
    def retrieval_for(course: str, question: str, *, with_bank: bool = False):
        from .bank import lookup_bank

        code = course.strip().upper()
        sub = get_subject(store, code)
        if not sub or not sub.textbook_file or textbook_dir is None:
            return [], None
        path = textbook_dir / sub.textbook_file
        if not path.exists():
            return [], None
        learned = learned_set(store, code)
        qv = None
        try:
            qv = llm.embed([question])[0]
        except Exception:
            qv = None
        conn = open_textbook(path)
        try:
            hits = retrieve(conn, question, qv, rag.CITATION_LIMIT, learned or None, file=sub.textbook_file)
            bank = lookup_bank(conn, question, qv, cache_key=str(path)) if with_bank else None
        finally:
            conn.close()
        return hits, bank

    def routing_for(course: str):
        current = {"code": course, "name": course}
        sub = get_subject(store, course)
        if sub:
            current["name"] = sub.course_name
        candidates = router.ai_candidates(store, textbook_dir)
        return router.routing_text(current, candidates), candidates, current

    def registered_course(raw: str) -> str:
        code = str(raw or "").strip().upper()
        sub = get_subject(store, code)
        if not sub or not sub.active:
            raise fail("科目未登记或已停用", 404)
        return code

    def resolve_input_course(course: str, question: str, images: list):
        candidates = router.ai_candidates(store, textbook_dir)
        current = {"code": course, "name": course}
        if course:
            course = registered_course(course)
            current = {"code": course, "name": get_subject(store, course).course_name}
            route = router.resolve_route(candidates, current, course)
        else:
            guess = router.route_question(llm, question, candidates, current, images=images)
            route = router.resolve_route(candidates, current, guess)
        return route.get("code") or "", route, router.routing_text(current, candidates)

    @app.post("/api/ask")
    async def ask_endpoint(request: Request) -> dict[str, Any]:
        b = await request.json()
        question = str(b.get("question") or "").strip()
        if not question:
            raise fail("问题不能为空")
        course = (b.get("course") or "").strip().upper()
        images = b.get("images") or []
        t0 = time.time()
        course, route, route_text = resolve_input_course(course, question, images)
        if course:
            hits, _ = retrieval_for(course, question)
            profile = rag.profile_text(store, course) + "\n\n" + route_text
            out = rag.ask(llm, question, hits=hits, profile=profile, images=images)
        else:
            out = rag.ask_general(llm, question, images=images)
        ms = int((time.time() - t0) * 1000)
        repo_conversation.save_turn(
            store,
            course=course or "GENERAL",
            kind="ask",
            question=question,
            answer=out["answer"],
            model=out["model"],
            ms=ms,
            citations=len(out["citations"]),
        )
        return {
            "ok": True,
            "answer": out["answer"],
            "citations": out["citations"],
            "model": out["model"],
            "ms": ms,
            "course": course or None,
            "question": question,
            "beyond": [],
            "uncertain": [],
            "maxChapterNo": max_learned(store, course) if course else None,
            "guard": "ok" if course else "no-progress",
            "subject": route
            or {
                "raw": "",
                "currentCode": course,
                "currentName": course,
                "code": course or None,
                "name": None,
                "mismatch": False,
                "reason": "",
            },
        }

    @app.post("/api/stream")
    async def stream_endpoint(request: Request) -> StreamingResponse:
        b = await request.json()
        question = str(b.get("question") or "").strip()
        my_answer = str(b.get("myAnswer") or "")
        course = (b.get("course") or "").strip().upper()
        images = b.get("images") or []
        detail = b.get("detail") or "full"

        def gen():
            t0 = time.time()
            text_parts: list[str] = []
            grade: dict | None = None
            source: str | None = None
            bank_snapshot: dict | None = None
            model_name: str | None = None
            try:
                effective_course, input_route, route_text = resolve_input_course(course, question, images)
                profile = ((rag.profile_text(store, effective_course) + "\n\n") if effective_course else "") + route_text

                if my_answer.strip():
                    hits, _ = retrieval_for(effective_course, f"{question} {my_answer}"[:400])
                    events = rag.review_stream(
                        llm,
                        question,
                        my_answer,
                        correct_answer=b.get("correctAnswer"),
                        hits=hits,
                        profile=profile,
                        images=images,
                        detail=detail,
                    )
                else:
                    hits, bank = retrieval_for(effective_course, question, with_bank=True)
                    events = rag.solve_stream(
                        llm,
                        question,
                        hits=hits,
                        profile=profile,
                        images=images,
                        detail=detail,
                        bank=bank,
                    )
                    if bank and bank.get("question") and bank.get("verdict") != "none":
                        source = "bank-answer" if bank["question"].get("answer") else "bank-no-answer"
                        q = bank["question"]
                        bank_snapshot = {
                            "qno": q.get("qno"),
                            "kind": q.get("kind"),
                            "score": bank["score"],
                            "chapter": q.get("chapter") or "",
                            "has_answer": bool(q.get("answer")),
                        }

                for ev in events:
                    kind = ev.get("type")
                    if kind == "meta":
                        model_name = ev.get("model")
                        if ev.get("mode") == "solve":
                            source = source or ev.get("source")
                            bank_snapshot = bank_snapshot or ev.get("bank")
                    elif kind == "grade":
                        grade = ev.get("grade")
                    elif kind == "delta":
                        text_parts.append(ev.get("text") or "")
                    elif kind == "done":
                        continue  # 由这里统一发 done（要带 ms）
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"

                subject_route = input_route
                yield f"data: {json.dumps({'type': 'subject', 'route': subject_route}, ensure_ascii=False)}\n\n"

                turn = repo_conversation.save_turn(
                    store,
                    course=effective_course or "GENERAL",
                    kind="grade" if my_answer.strip() else "solve",
                    question=question,
                    answer="".join(text_parts),
                    student_input=my_answer or None,
                    detail=detail,
                    source=source,
                    model=model_name,
                    ms=int((time.time() - t0) * 1000),
                    grade=grade,
                    bank=bank_snapshot,
                )
                yield f"data: {json.dumps({'type': 'turn', 'conversationId': turn['conversationId'], 'messageId': turn['assistantMessageId']}, ensure_ascii=False)}\n\n"
                if subject_route is not None:
                    yield f"data: {json.dumps({'type': 'done', 'ms': int((time.time() - t0) * 1000), 'model': model_name or ''}, ensure_ascii=False)}\n\n"
                else:
                    yield f"data: {json.dumps({'type': 'done', 'ms': int((time.time() - t0) * 1000), 'model': model_name or ''}, ensure_ascii=False)}\n\n"
            except Exception as e:  # 模型报错要推给前端，不能静默断开
                yield f"data: {json.dumps({'type': 'error', 'message': str(e)}, ensure_ascii=False)}\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.post("/api/review")
    async def review_endpoint(request: Request) -> dict[str, Any]:
        """非流式批改（/api/stream 的同步版本），形状对齐 ReviewResponse。"""

        b = await request.json()
        question = str(b.get("question") or "").strip()
        my_answer = str(b.get("myAnswer") or "")
        if not question:
            raise fail("题目不能为空")
        course = (b.get("course") or "").strip().upper()
        images = b.get("images") or []
        t0 = time.time()
        course, route, route_text = resolve_input_course(course, question, images)
        hits, _ = retrieval_for(course, f"{question} {my_answer}"[:400])
        profile = ((rag.profile_text(store, course) + "\n\n") if course else "") + route_text
        result = rag.review(
            llm,
            question,
            my_answer,
            correct_answer=b.get("correctAnswer"),
            hits=hits,
            profile=profile,
            images=images,
            detail=b.get("detail") or "full",
        )
        ms = int((time.time() - t0) * 1000)
        view = {
            "mode": "grade" if my_answer.strip() else "solve",
            "verdict": result["verdict"],
            "error_type": result["error_type"],
            "errorTypeLabel": rag.ERROR_TYPE_LABEL.get(result["error_type"], result["error_type"]),
            "cause": result["cause"],
            "correction": result["correction"],
            "hints": result["hints"],
            "related_kps": result["related_kps"],
            "references": result["references"],
            "input_kind": result["input_kind"],
            "inputKindLabel": rag.INPUT_KIND_LABEL.get(result["input_kind"], result["input_kind"]),
            "beyond": [],
            "uncertain": [],
            "maxChapterNo": max_learned(store, course) if course else None,
            "model": result["model"],
            "ms": ms,
        }
        turn = repo_conversation.save_turn(
            store,
            course=course or "GENERAL",
            kind="grade",
            question=question,
            answer=result["correction"],
            student_input=my_answer or None,
            model=result["model"],
            ms=ms,
            grade=result,
        )
        return {
            "ok": True,
            "mode": view["mode"],
            "view": {**view, "subject": route},
            "subject": route,
            "question": question,
            "myAnswer": my_answer or None,
            "turn": {
                "conversationId": turn["conversationId"],
                "userMessageId": turn["userMessageId"],
                "assistantMessageId": turn["assistantMessageId"],
            },
        }


    # ── 科目增删改（添加 / 改名 / 停用） ──────────────────
    def subject_payload(code: str) -> dict[str, Any] | None:
        return next(
            (s for s in _subject_summaries(store, textbook_dir, include_archived=True) if s["code"] == code.upper()),
            None,
        )

    @app.post("/api/courses")
    async def course_add(request: Request) -> dict[str, Any]:
        b = await request.json()
        code = str(b.get("code") or "").strip().upper()
        if not code:
            raise fail("code 必填（如 DS、MATH2）")
        try:
            s = register_subject(
                store,
                code,
                str(b.get("name") or code),
                textbook_file=b.get("textbookFile"),
                ai_enabled=bool(b.get("aiEnabled", False)),
                note=b.get("note"),
            )
        except ValueError as e:
            raise fail(str(e)) from e
        ready = bool(s.textbook_file)
        return {
            "ok": True,
            "subject": subject_payload(code),
            "message": f"已添加科目 {s.course_name}（{s.course_code}）" + ("，知识库已就绪" if ready else "，知识库待构建"),
        }

    @app.patch("/api/courses/{code}")
    async def course_update(code: str, request: Request) -> dict[str, Any]:
        b = await request.json()
        key = code.strip().upper()
        if get_subject(store, key) is None:
            raise fail(f"科目 {key} 不存在")
        sets: list[str] = []
        args: list[Any] = []
        if b.get("name"):
            sets.append("course_name = ?")
            args.append(str(b["name"]).strip())
        if "note" in b:
            sets.append("note = ?")
            args.append(b.get("note"))
        if "textbookFile" in b:
            sets.append("textbook_file = ?")
            args.append(b.get("textbookFile"))
        if "active" in b:
            sets.append("active = ?")
            args.append(1 if b["active"] else 0)
        if sets:
            store.x(
                f"UPDATE subject SET {', '.join(sets)}, updated_at = datetime('now') WHERE course_code = ?",
                (*args, key),
            )
            store.event("subject_updated", ref_type="subject", payload={"code": key})
        return {"ok": True, "subject": subject_payload(key)}

    @app.delete("/api/courses/{code}")
    def course_archive(code: str) -> dict[str, Any]:
        key = code.strip().upper()
        if get_subject(store, key) is None:
            raise fail(f"科目 {key} 不存在")
        set_active(store, key, False)
        return {"ok": True, "message": f"已停用 {key}：进度/错题/习惯都保留，重新启用即可恢复"}

    @app.post("/api/mistakes")
    async def mistake_create(request: Request) -> dict[str, Any]:
        b = await request.json()
        images = b.get("images") or []
        artifact_id = None
        raw_text = b.get("raw_text")
        if images:
            artifact_id = vision.save_image_artifact(store, images[0], "mistake")
            if not raw_text:
                try:
                    raw_text = vision.extract_image(llm, store, images[0], "question")["text"]
                except Exception:
                    raw_text = None
        try:
            m = add_mistake(
                store,
                course_code=registered_course(b["course"]) if b.get("course") else None,
                title=b.get("title") or ("图片题" if artifact_id else "错题"),
                raw_text=raw_text,
                my_answer=b.get("my_answer"),
                correct_answer=b.get("correct_answer"),
                error_type=b.get("error_type"),
                error_detail=b.get("error_detail"),
                kp_codes=b.get("kp_codes"),
                source="photo" if artifact_id else "text",
            )
        except ValueError as e:
            raise fail(str(e)) from e
        if artifact_id:
            store.x("UPDATE mistake SET artifact_id = ? WHERE id = ?", (artifact_id, m.id))
        return {"ok": True, "mistake": mistake_json(get_mistake(store, m.id)), "transcribed": raw_text}

    @app.get("/api/mistakes/{mistake_id}/image")
    def mistake_image(mistake_id: int):
        row = store.one(
            """SELECT a.path FROM mistake m JOIN artifact a ON a.id = m.artifact_id
               WHERE m.id = ?""",
            (mistake_id,),
        )
        if not row or not Path(row["path"]).exists():
            raise HTTPException(404, "没有原图")
        return FileResponse(row["path"])

    @app.post("/api/mistakes/{mistake_id}/image")
    async def mistake_attach(mistake_id: int, request: Request) -> dict[str, Any]:
        b = await request.json()
        data_url = b.get("image") or ""
        if not data_url:
            raise fail("image 必填")
        art = vision.save_image_artifact(store, data_url, "mistake")
        store.x(
            "UPDATE mistake SET artifact_id = ?, source = 'photo' WHERE id = ?", (art, mistake_id)
        )
        return {"ok": True, "mistake": mistake_json(get_mistake(store, mistake_id))}

    @app.post("/api/todos/extract")
    async def todo_extract(request: Request) -> dict[str, Any]:
        b = await request.json()
        image = b.get("image")
        text = str(b.get("text") or "").strip()
        try:
            if not text and image:
                text = vision.extract_image(llm, store, image, "question")["text"]
            if not text:
                raise fail("请上传任务截图或粘贴任务文字")
            out = extract_todo_drafts(llm, text, _today())
        except ValueError as e:
            raise fail(str(e)) from e
        for t in out["todos"]:
            t["course_code"] = resolve_course_by_name(store, t.get("course"))
        return {"ok": True, **out, "text": text}

    @app.post("/api/timetable/parse")
    async def timetable_parse(request: Request) -> dict[str, Any]:
        b = await request.json()
        image = b.get("image")
        text = str(b.get("text") or "").strip()
        try:
            if not text and image:
                text = vision.extract_image(llm, store, image, "question")["text"]
            if not text:
                raise fail("请上传课表图片或粘贴课表文字")
            out = timetable.parse_timetable(llm, store, text)
        except ValueError as e:
            raise fail(str(e)) from e
        return {"ok": True, **out, "text": text}

    @app.post("/api/timetable/match")
    async def timetable_match(request: Request) -> dict[str, Any]:
        b = await request.json()
        titles = [str(t).strip() for t in (b.get("titles") or []) if str(t).strip()]
        if not titles or len(titles) > 60:
            raise fail("titles 必须是 1–60 个课程名")
        result = course_match.match_courses(
            store,
            textbook_dir or Path("data/textbook"),
            courses=list(dict.fromkeys(titles)),
            use_model=b.get("useModel", True) is not False,
        )
        return {
            "ok": True,
            "model": "course-match",
            "candidates": [
                {"code": lib.code, "name": lib.name, "from": "textbook"} for lib in result["libraries"]
            ],
            "matches": [
                {
                    "title": m["name"],
                    "code": m["code"] or "",
                    "name": m["library"].name if m["library"] else m["name"],
                    "reason": m["reason"],
                    "tier": m["tier"],
                    "confidence": m["confidence"],
                    "needsConfirm": m["needs_confirm"],
                }
                for m in result["courses"]
            ],
        }

    # ── 课程匹配 / 别名确认 / 通用工具 ───────────────────
    @app.get("/api/subjects/match")
    def subjects_match(model: str | None = None) -> dict[str, Any]:
        result = course_match.match_courses(
            store, textbook_dir or Path("data/textbook"), use_model=model != "0"
        )
        enabled = {
            s.course_code for s in list_subjects(store) if s.ai_enabled
        }
        return {
            "ok": True,
            "courses": [
                {
                    "name": m["name"],
                    "code": m["code"],
                    "tier": m["tier"],
                    "confidence": m["confidence"],
                    "reason": m["reason"],
                    "needs_confirm": m["needs_confirm"],
                    "ai_enabled": bool(m["code"] and m["code"] in enabled),
                    "library": course_match.library_json(m["library"]),
                }
                for m in result["courses"]
            ],
            "libraries": [
                {
                    "code": lib.code,
                    "name": lib.name,
                    "file": lib.file,
                    "chapters": lib.chapters,
                    "chapter_nos": lib.chapter_nos,
                    "chunks": lib.chunks,
                }
                for lib in result["libraries"]
            ],
        }

    @app.post("/api/subjects/alias")
    async def subjects_alias(request: Request) -> dict[str, Any]:
        b = await request.json()
        alias = str(b.get("alias") or "").strip()
        code = str(b.get("code") or "").strip().upper()
        if not alias or not code:
            raise fail("alias 与 code 都必填")
        accepted = bool(b.get("accepted"))
        course_match.confirm_alias(store, alias, code, accepted)
        return {
            "ok": True,
            "message": f"已确认：{alias} → {code}" if accepted else f"已否决：{alias} ↛ {code}",
        }

    @app.post("/api/tools/{name}")
    async def run_tool_endpoint(name: str, request: Request) -> dict[str, Any]:
        body = await request.json()
        try:
            result = tools.run_tool(store, name, body if isinstance(body, dict) else {})
        except ValueError as e:
            raise fail(str(e)) from e
        return {"ok": True, "result": result}

    @app.post("/api/timetable/apply")
    async def timetable_apply(request: Request) -> dict[str, Any]:
        b = await request.json()
        raw = b.get("rows") or []
        if not isinstance(raw, list) or not raw:
            raise fail("没有可导入的课程行")
        if len(raw) > 100:
            raise fail("一次最多导入 100 行")
        if any(not isinstance(row, dict) for row in raw):
            raise fail("课程行必须是对象")
        try:
            out = timetable.apply_timetable(store, raw, week_start=int(b.get("weekStart", 1)), week_end=b.get("weekEnd"))
        except (ValueError, TypeError) as exc:
            raise fail(str(exc)) from exc
        return {"ok": True, **out}

    @app.post("/api/habits/extract")
    async def habits_extract(request: Request) -> dict[str, Any]:
        b = await request.json()
        text = str(b.get("text") or "").strip()
        course = (b.get("course") or "").strip().upper() or None
        if not text:
            raise fail("材料不能为空")
        out = extract_habits(llm, text, course=course)
        written = record_inferred(
            store,
            out["habits"],
            course=course,
            source_type=b.get("sourceType") or "manual_text",
            source_id=b.get("sourceId"),
        )
        rebuild = rebuild_habits(store, course)
        store.event(
            "habit_extract",
            ref_type="habit",
            payload={
                "course": course,
                "candidates": len(out["habits"]),
                "enough": out["enough_evidence"],
                "ms": out["ms"],
                "model": out["model"],
            },
        )
        return {
            "ok": True,
            "habits": out["habits"],
            "enough_evidence": out["enough_evidence"],
            "model": out["model"],
            "ms": out["ms"],
            "written": written,
            "rebuild": rebuild,
        }

    @app.post("/api/habits/{habit_id}/reject")
    def habit_reject(habit_id: int, course: str | None = None) -> dict[str, Any]:
        rows = list_habits(store, course=course, active_only=False)
        row = next((r for r in rows if int(r["id"]) == habit_id), None)
        if row is None:
            raise HTTPException(404, "习惯不存在")
        record_rejected(
            store,
            dimension=row["dimension"],
            key=row["key"],
            course=row["course_code"],
            context=row["context"],
            reason="用户否决",
        )
        rebuild_habits(store, row["course_code"])
        return {"ok": True}

    @app.post("/api/habits/rebuild")
    def habits_rebuild(course: str | None = None) -> dict[str, Any]:
        out = rebuild_habits(store, course)
        return {"ok": True, **out}

    @app.get("/api/habits/status")
    def habits_status() -> dict[str, Any]:
        return {
            "ok": True,
            "pending": 0,
            "running": False,
            "processed": 0,
            "failed": 0,
            "lastError": None,
            "lastAt": None,
        }

    @app.post("/api/habits/manual/{habit_id}")
    async def habits_manual_patch(habit_id: int, request: Request) -> dict[str, Any]:
        b = await request.json()
        rows = list_habits(store, active_only=False)
        row = next((r for r in rows if int(r["id"]) == habit_id), None)
        if row is None or row["source"] != "manual":
            raise fail("只能修改你自己填写的习惯")
        conn = store.habit_db(row["course_code"])
        conn.execute(
            """UPDATE habit SET dimension=?, key=?, value=?, confidence=1, status='active',
                 updated_at=datetime('now') WHERE id=?""",
            (
                b.get("dimension") or row["dimension"],
                b.get("key") or row["key"],
                b.get("value") or row["value"],
                habit_id,
            ),
        )
        conn.commit()
        return {"ok": True, "message": "已更新"}

    @app.post("/api/extract-image")
    async def extract_image_endpoint(request: Request) -> dict[str, Any]:
        b = await request.json()
        image = b.get("image") or ""
        if not image:
            raise fail("image 必填")
        try:
            out = vision.extract_image(llm, store, image, b.get("kind") or "question")
        except ValueError as e:
            raise fail(str(e)) from e
        return {"ok": True, **out}

    @app.get("/api/turns/{assistant_id}")
    def turn_get(assistant_id: int) -> dict[str, Any]:
        turn = repo_conversation.get_turn(store, assistant_id)
        if not turn:
            raise HTTPException(404, "这一轮不存在")
        return {"ok": True, "turn": turn}

    @app.get("/api/turns")
    def turns_list(course: str, limit: int = 20) -> dict[str, Any]:
        return {"ok": True, "turns": repo_conversation.list_turns(store, course, limit)}

    @app.get("/api/profile")
    def profile_get(course: str) -> dict[str, Any]:
        return {"ok": True, "course": course.upper(), "profile": rag.profile_text(store, course)}

    @app.get("/api/profile/prompt")
    def profile_prompt(course: str) -> dict[str, Any]:
        return {"ok": True, "text": rag.profile_text(store, course)}

    @app.get("/api/textbook")
    def textbook_info_endpoint(course: str) -> dict[str, Any]:
        sub = get_subject(store, course)
        if sub is None:
            raise fail(f"科目 {course.upper()} 未登记")
        if not sub.textbook_file or textbook_dir is None:
            return {"ok": False, "error": "该科目还没有教材库"}
        path = textbook_dir / sub.textbook_file
        if not path.exists():
            return {"ok": False, "error": "教材库文件不存在"}
        conn = open_textbook(path)
        try:
            return {"ok": True, **textbook_info(conn)}
        finally:
            conn.close()

    @app.get("/api/progress/overview")
    def progress_overview() -> dict[str, Any]:
        subs = []
        for s in list_subjects(store):
            learned = sorted(learned_set(store, s.course_code))
            subs.append(
                {
                    "code": s.course_code,
                    "name": s.course_name,
                    "maxChapterNo": max_learned(store, s.course_code),
                    "learnedCount": len(learned),
                    "learned": learned,
                }
            )
        return {"ok": True, "subjects": subs}


    # ── SPA 兜底：放在所有 /api 路由之后 ──────────────────
    if has_spa:

        @app.get("/", include_in_schema=False)
        def index() -> FileResponse:
            return FileResponse(web_dist / "index.html")  # type: ignore[operator]

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str) -> Any:
            if path.startswith("api/"):
                return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
            return FileResponse(web_dist / "index.html")  # type: ignore[operator]

    return app


def create_default_web_app() -> FastAPI:
    import os

    from .llm import load_env_file

    load_env_file(Path(".env"))
    db_path = Path(os.environ.get("DB_PATH") or "data/learner.db")
    web_dist = Path(os.environ.get("WEB_DIST") or "web/dist")
    textbook_dir = Path(os.environ.get("TEXTBOOK_DIR") or "data/textbook")
    store = open_store(db_path)
    return create_web_app(store, web_dist=web_dist, textbook_dir=textbook_dir)
