"""Todo 任务清单：截止时间与预计耗时是硬字段，排期时按未完成读取。"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass

from .db import Store
from .planning import normalize_prefer_window, prefer_window_label
from .timeutil import is_real_date

TODO_MIN_MINUTES = 5
TODO_MAX_MINUTES = 24 * 60


@dataclass(slots=True)
class TodoRow:
    id: int
    title: str
    due_date: str
    est_minutes: int
    prefer_window: str
    done: bool
    course_code: str | None = None
    detail: str | None = None
    source: str = "manual"


def _to_todo(r) -> TodoRow:
    return TodoRow(
        id=int(r["id"]),
        title=r["title"],
        due_date=r["due_date"],
        est_minutes=int(r["est_minutes"]),
        prefer_window=r["prefer_window"],
        done=bool(r["done"]),
        course_code=r["course_code"],
        detail=r["detail"],
        source=r["source"],
    )


def _require_title(raw: str | None) -> str:
    v = str(raw or "").strip()
    if not v:
        raise ValueError("任务名不能为空")
    if len(v) > 80:
        raise ValueError("任务名最多 80 字，具体要求写进 detail")
    return v


def _require_date(raw: str | None) -> str:
    v = str(raw or "").strip()
    if not v:
        raise ValueError("截止时间必填：识别不到就自己填一个（YYYY-MM-DD）")
    if not is_real_date(v):
        raise ValueError(f"截止时间格式不对（要 YYYY-MM-DD，收到 {v}）")
    return v


def _require_minutes(raw: object) -> int:
    try:
        v = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError("预计耗时必填：填一个大概要多少分钟") from None
    r = round(v)
    if r < TODO_MIN_MINUTES or r > TODO_MAX_MINUTES:
        raise ValueError(f"预计耗时要在 {TODO_MIN_MINUTES}~{TODO_MAX_MINUTES} 分钟之间")
    return r


def create_todo(
    store: Store,
    *,
    title: str,
    due_date: str,
    est_minutes: int,
    course_code: str | None = None,
    detail: str | None = None,
    prefer_window: str = "any",
    source: str = "manual",
    artifact_id: int | None = None,
) -> TodoRow:
    t = _require_title(title)
    d = _require_date(due_date)
    m = _require_minutes(est_minutes)
    p = normalize_prefer_window(prefer_window)
    detail_v = detail.strip()[:2000] if detail and detail.strip() else None
    tid = store.x(
        """INSERT INTO todo (course_code, title, detail, due_date, est_minutes,
                             prefer_window, source, artifact_id)
           VALUES (?,?,?,?,?,?,?,?)""",
        (
            (course_code or "").strip().upper() or None,
            t,
            detail_v,
            d,
            m,
            p,
            source,
            artifact_id,
        ),
    )
    store.event("todo_created", ref_type="todo", ref_id=tid, payload={"title": t, "due": d})
    return get_todo(store, tid)  # type: ignore[return-value]


def get_todo(store: Store, todo_id: int) -> TodoRow | None:
    row = store.one("SELECT * FROM todo WHERE id = ?", (todo_id,))
    return _to_todo(row) if row else None


def update_todo(store: Store, todo_id: int, **patch) -> TodoRow:
    cur = get_todo(store, todo_id)
    if cur is None:
        raise ValueError("任务不存在")
    title = _require_title(patch["title"]) if "title" in patch else cur.title
    due = _require_date(patch["due_date"]) if "due_date" in patch else cur.due_date
    est = _require_minutes(patch["est_minutes"]) if "est_minutes" in patch else cur.est_minutes
    prefer = (
        normalize_prefer_window(patch["prefer_window"])
        if "prefer_window" in patch
        else cur.prefer_window
    )
    detail = patch.get("detail", cur.detail)
    course = patch.get("course_code", cur.course_code)
    done = bool(patch.get("done", cur.done))
    done_at = (_dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S") if done else None)
    store.x(
        """UPDATE todo SET course_code=?, title=?, detail=?, due_date=?, est_minutes=?,
               prefer_window=?, done=?, done_at=?, updated_at=datetime('now')
           WHERE id=?""",
        (course, title, detail, due, est, prefer, 1 if done else 0, done_at, todo_id),
    )
    if done != cur.done:
        store.event("todo_done" if done else "todo_reopen", ref_type="todo", ref_id=todo_id, payload={"title": title})
    else:
        store.event("todo_updated", ref_type="todo", ref_id=todo_id, payload={"title": title, "due": due})
    return get_todo(store, todo_id)  # type: ignore[return-value]


def set_done(store: Store, todo_id: int, done: bool = True) -> TodoRow:
    return update_todo(store, todo_id, done=done)


def delete_todo(store: Store, todo_id: int) -> bool:
    row = get_todo(store, todo_id)
    if row is None:
        return False
    store.x("DELETE FROM todo WHERE id = ?", (todo_id,))
    store.event("todo_deleted", ref_type="todo", ref_id=todo_id, payload={"title": row.title})
    return True


def list_todos(
    store: Store, *, course: str | None = None, include_done: bool = False
) -> list[TodoRow]:
    where: list[str] = []
    args: list[object] = []
    if not include_done:
        where.append("done = 0")
    if course:
        where.append("course_code = ?")
        args.append(course.strip().upper())
    sql = "SELECT * FROM todo"
    if where:
        sql += " WHERE " + " AND ".join(where)
    return [_to_todo(r) for r in store.q(sql + " ORDER BY due_date, id", args)]


def plan_lines(store: Store, today: str, *, limit: int = 20) -> dict[str, object]:
    """排期前读进上下文的待办清单：格式与 TS 的 todoPlanLines 一致。"""

    rows = list_todos(store, include_done=False)[:limit]
    lines: list[str] = []
    for t in rows:
        prefer = (
            f" · 期望时段 {prefer_window_label(t.prefer_window)}"
            if t.prefer_window != "any"
            else ""
        )
        late = "（已过期）" if t.due_date < today else ""
        course = f"[{t.course_code}] " if t.course_code else ""
        detail = f"（{t.detail[:40]}）" if t.detail else ""
        lines.append(
            f"- [#{t.id}] {t.due_date} 截止{prefer} · 预计 {t.est_minutes} 分钟{late} · "
            f"{course}{t.title}{detail}"
        )
    total = int(store.one("SELECT COUNT(*) AS c FROM todo WHERE done = 0")["c"])  # type: ignore[index]
    return {"lines": lines, "count": len(rows), "total": total}
