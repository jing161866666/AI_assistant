"""FastAPI 接口：把第一、二阶段的能力暴露成 HTTP。

只做薄路由：校验在 repo 层，算法在纯函数层；这里不写业务判断。
启动：

    uvicorn study_core.api:app --app-dir python
（app 走默认 data/learner.db；测试用 create_app(store) 注入内存库。）
"""

from __future__ import annotations

import os
from datetime import date as date_cls
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse

from .db import Store, open_store
from .llm import check_env, load_env_file
from .planning import plan_study
from .repo_habit import add_manual, list_habits
from .repo_progress import list_chapter_progress
from .repo_schedule import (
    add_exception,
    insert_schedule,
    list_capacity,
    list_exceptions,
    list_preferences,
    list_schedules,
    week_view,
)
from .repo_subject import list_subjects, register_subject, set_ai_subjects
from .repo_term import active_term, teaching_days
from .repo_todo import create_todo, list_todos, set_done
from .retrieval import fts_search, open_textbook, textbook_info
from .schedule import read_study_limits
from .timeutil import add_days, resolve_week

try:  # Pydantic v2
    from pydantic import BaseModel
except ImportError:  # pragma: no cover
    raise


class TodoIn(BaseModel):
    title: str
    due_date: str
    est_minutes: int
    course_code: str | None = None
    detail: str | None = None
    prefer_window: str = "any"


class ScheduleIn(BaseModel):
    title: str
    start_time: str
    end_time: str
    weekday: int | None = None
    date: str | None = None
    recurring: bool = False
    week_start: int = 1
    week_end: int = 16
    week_parity: Literal["all", "odd", "even"] = "all"
    category: Literal["academic", "life", "work", "rest", "plan"] = "academic"
    flexibility: Literal[0, 1, 2] = 0
    course_code: str | None = None
    intent: str | None = None


class SubjectIn(BaseModel):
    code: str
    name: str
    textbook_file: str | None = None
    ai_enabled: bool = False


class ManualHabitIn(BaseModel):
    dimension: str
    key: str
    value: str
    course: str | None = None
    context: str | None = None


class PlanIn(BaseModel):
    start: str
    end: str
    per_day_minutes: int = 120
    min_chunk: int = 25
    max_chunk: int = 60
    week_cap: int | None = None
    courses: list[str] | None = None
    weights: dict[str, float] | None = None
    use_preferences: bool = True


def default_week(term) -> tuple[str, str]:
    """今天所在的自然周（周一~周日），并夹在学期范围内。"""

    today = date_cls.today()
    weekday = today.isoweekday()
    monday = add_days(today.isoformat(), -(weekday - 1))
    week = resolve_week(monday, term.start_date)
    if week < 1:
        monday = term.start_date
    elif week > term.total_weeks:
        monday = add_days(term.start_date, (term.total_weeks - 1) * 7)
    return monday, add_days(monday, 6)


def create_app(store: Store, *, textbook_dir: str | Path | None = None) -> FastAPI:
    app = FastAPI(title="AI 学习伙伴 · study-core", version="0.3.0")

    def fail(e: Exception) -> HTTPException:
        return HTTPException(status_code=400, detail=str(e))

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        """不依赖外网 CDN 的测试首页（/docs 的 Swagger UI 需要联网加载）。"""

        links = [
            ("/api/health", "健康检查：库路径、表数量、模型环境自检"),
            ("/api/week", "本周视图：每天的时间块、空档、冲突"),
            ("/api/todos", "未完成 Todo 清单"),
            ("/api/subjects", "科目注册表与 AI 辅助开关"),
            ("/api/habits?course=PHY", "习惯（通识 + 指定科目）"),
            ("/api/progress/PHY", "章节进度"),
            ("/api/search?file=course-phy.db&q=薄膜干涉", "教材全文检索（FTS + 子串兜底）"),
        ]
        rows = "\n".join(
            f'<li><a href="{href}">{label}</a><code>{href}</code></li>' for href, label in links
        )
        return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>study-core · Python 版接口</title>
<style>
  body {{ margin: 0; padding: 32px; background: #f6f5f1; color: #1b1a17;
         font: 14px/1.7 "Segoe UI", "PingFang SC", "Microsoft YaHei", system-ui, sans-serif; }}
  main {{ max-width: 760px; margin: 0 auto; background: #fff; border: 1px solid #e7e3da;
         border-radius: 16px; padding: 24px 28px; }}
  h1 {{ font-size: 18px; margin: 0 0 4px; }}
  p.sub {{ color: #5f5a50; margin: 0 0 18px; font-size: 12.5px; }}
  ul {{ list-style: none; padding: 0; margin: 0; display: grid; gap: 8px; }}
  li {{ border: 1px solid #e7e3da; border-radius: 10px; padding: 10px 12px; }}
  li a {{ color: #2a4a86; text-decoration: none; font-weight: 600; }}
  li a:hover {{ text-decoration: underline; }}
  li code {{ display: block; color: #6f6a5f; font-size: 11.5px; margin-top: 2px; }}
  footer {{ margin-top: 18px; color: #6f6a5f; font-size: 12px; }}
</style></head>
<body><main>
  <h1>AI 学习伙伴 · Python 版接口</h1>
  <p class="sub">独立运行，不依赖 Node / TS 版；数据库：{store.path}</p>
  <ul>
{rows}
  </ul>
  <footer>POST 接口（Todo/日程/排期/习惯）请看 <a href="/docs">/docs</a>；该页面需要联网加载 Swagger UI。</footer>
</main></body></html>"""

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        tables = store.q("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        return {
            "ok": True,
            "db": store.path,
            "tables": len(tables),
            "llm": check_env(),
            "textbook_dir": str(textbook_dir) if textbook_dir else None,
        }

    @app.get("/api/week")
    def week(start: str | None = None, end: str | None = None) -> dict[str, Any]:
        term = active_term(store)
        s, e = (start, end) if start and end else default_week(term)
        if s > e:
            raise HTTPException(400, "start 不能晚于 end")
        view = week_view(store, s, e)
        return {
            "start": s,
            "end": e,
            "week": resolve_week(s, term.start_date),
            "days": [
                {
                    "date": d["date"],
                    "weekday": d["weekday"],
                    "occurrences": [
                        {
                            "title": o.title,
                            "start": o.start,
                            "end": o.end,
                            "category": o.category,
                            "course_code": o.course_code,
                        }
                        for o in d["occurrences"]
                    ],
                    "free": [
                        {"start": f.start, "end": f.end, "minutes": f.minutes, "penalty": f.penalty}
                        for f in d["free"]
                    ],
                }
                for d in view["days"]
            ],
            "conflicts": [
                {"date": c.date, "start": c.overlap_start, "end": c.overlap_end, "detail": c.detail}
                for c in view["conflicts"]
            ],
        }

    @app.get("/api/schedules")
    def schedules() -> list[dict[str, Any]]:
        return [
            {
                "id": s.id,
                "title": s.title,
                "start": s.start_time,
                "end": s.end_time,
                "weekday": s.weekday,
                "date": s.date,
                "recurring": s.recurring,
                "category": s.category,
                "course_code": s.course_code,
                "flexibility": s.flexibility,
            }
            for s in list_schedules(store)
        ]

    @app.post("/api/schedules", status_code=201)
    def add_schedule(body: ScheduleIn) -> dict[str, Any]:
        try:
            row = insert_schedule(store, **body.model_dump())
        except ValueError as e:
            raise fail(e) from e
        return {"id": row.id, "title": row.title}

    @app.post("/api/schedules/{schedule_id}/exceptions", status_code=201)
    def add_schedule_exception(
        schedule_id: int,
        date: str,
        kind: Literal["cancel", "reschedule", "extra"],
        new_date: str | None = None,
        new_start: str | None = None,
        new_end: str | None = None,
        note: str | None = None,
    ) -> dict[str, int]:
        try:
            eid = add_exception(
                store,
                date=date,
                kind=kind,
                schedule_id=schedule_id,
                new_date=new_date,
                new_start=new_start,
                new_end=new_end,
                note=note,
            )
        except ValueError as e:
            raise fail(e) from e
        return {"id": eid}

    @app.get("/api/todos")
    def todos(include_done: bool = False, course: str | None = None) -> list[dict[str, Any]]:
        return [
            {
                "id": t.id,
                "title": t.title,
                "due_date": t.due_date,
                "est_minutes": t.est_minutes,
                "prefer_window": t.prefer_window,
                "done": t.done,
                "course_code": t.course_code,
            }
            for t in list_todos(store, course=course, include_done=include_done)
        ]

    @app.post("/api/todos", status_code=201)
    def add_todo(body: TodoIn) -> dict[str, Any]:
        try:
            t = create_todo(store, **body.model_dump())
        except ValueError as e:
            raise fail(e) from e
        return {"id": t.id, "title": t.title}

    @app.post("/api/todos/{todo_id}/done")
    def done(todo_id: int, done: bool = True) -> dict[str, Any]:
        try:
            t = set_done(store, todo_id, done)
        except ValueError as e:
            raise fail(e) from e
        return {"id": t.id, "done": t.done}

    @app.get("/api/subjects")
    def subjects() -> list[dict[str, Any]]:
        return [
            {
                "code": s.course_code,
                "name": s.course_name,
                "ai_enabled": s.ai_enabled,
                "textbook_file": s.textbook_file,
            }
            for s in list_subjects(store)
        ]

    @app.post("/api/subjects", status_code=201)
    def add_subject(body: SubjectIn) -> dict[str, str]:
        try:
            s = register_subject(
                store,
                body.code,
                body.name,
                textbook_file=body.textbook_file,
                ai_enabled=body.ai_enabled,
            )
        except ValueError as e:
            raise fail(e) from e
        return {"code": s.course_code, "name": s.course_name}

    @app.post("/api/subjects/ai")
    def set_ai(codes: list[str]) -> dict[str, list[str]]:
        try:
            return {"enabled": set_ai_subjects(store, codes)}
        except ValueError as e:
            raise fail(e) from e

    @app.get("/api/progress/{course}")
    def progress(course: str) -> dict[str, Any]:
        rows = list_chapter_progress(store, course)
        return {
            "course": course.upper(),
            "chapters": [
                {"chapter_no": r["chapter_no"], "status": r["status"], "title": r["chapter_title"]}
                for r in rows
            ],
        }

    @app.get("/api/habits")
    def habits(course: str | None = None) -> list[dict[str, Any]]:
        return list_habits(store, course=course)

    @app.post("/api/habits/manual", status_code=201)
    def add_habit(body: ManualHabitIn) -> dict[str, int]:
        try:
            hid = add_manual(store, **body.model_dump())
        except ValueError as e:
            raise fail(e) from e
        return {"id": hid}

    @app.post("/api/plan")
    def preview_plan(body: PlanIn) -> dict[str, Any]:
        term = active_term(store)
        weights = list(body.weights.items()) if body.weights else []
        try:
            blocks = plan_study(
                start=body.start,
                end=body.end,
                term=term,
                rows=list_schedules(store),
                exceptions=list_exceptions(store),
                teaching_days=teaching_days(store, body.start, body.end),
                prefs=list_preferences(store),
                limits=read_study_limits(list_capacity(store)),
                weights=weights,
                per_day_minutes=body.per_day_minutes,
                min_chunk=body.min_chunk,
                max_chunk=body.max_chunk,
                week_cap=body.week_cap,
                courses=body.courses,
                use_preferences=body.use_preferences,
            )
        except ValueError as e:
            raise fail(e) from e
        return {
            "blocks": [
                {"date": b.date, "start": b.start, "end": b.end, "minutes": b.minutes, "kind": b.kind, "label": b.label}
                for b in blocks
            ]
        }

    @app.get("/api/search")
    def search(file: str, q: str, k: int = 6, learned: str | None = None) -> dict[str, Any]:
        """全文检索（FTS5）。向量路需要 embedding Key，见 retrieval.retrieve。"""

        if textbook_dir is None:
            raise HTTPException(400, "未配置 textbook_dir")
        path = Path(textbook_dir) / file
        try:
            conn = open_textbook(path)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e)) from e
        learned_set = None
        if learned:
            learned_set = {int(x) for x in learned.split(",") if x.strip()}
        try:
            hits = fts_search(conn, q, k, learned_set, file=file)
            info = textbook_info(conn)
        finally:
            conn.close()
        return {
            "file": file,
            "textbook": info,
            "hits": [
                {"chunk_id": h.chunk_id, "chapter": h.chapter, "page": h.page, "score": h.score, "via": h.via}
                for h in hits
            ],
        }

    return app


def create_default_app() -> FastAPI:
    """给 uvicorn 用的工厂：python -m uvicorn study_core.api:create_default_app --factory"""

    load_env_file(Path(".env"))  # 可选：复用项目根的模型 Key 配置
    db_path = os.environ.get("DB_PATH") or str(Path("data") / "learner.db")
    store = open_store(db_path)
    return create_app(store, textbook_dir=Path("data") / "textbook")
