"""习惯记忆层：事件只追加，结论表（habit / habit_evidence）幂等重算。

来源分两类：
- 模型推断：写 event(habit_inferred) → rebuild_habits 重算，证据按 (source_type, source_id) 去重；
- 用户自述：source='manual'、confidence=1，重算时永远保留（不会被模型重算删掉）。
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Sequence

from .db import Store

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
)

CONFIDENCE_MIN = 0.45
CONFIDENCE_STEP = 0.15
CONFIDENCE_MAX = 0.95


def _norm_course(course: str | None) -> str | None:
    c = (course or "").strip().upper()
    return c or None


def _check_dimension(dimension: str) -> str:
    d = (dimension or "").strip()
    if d not in HABIT_DIMENSIONS:
        raise ValueError(f"未知维度：{d}（可用：{' / '.join(HABIT_DIMENSIONS)}）")
    return d


def record_inferred(
    store: Store,
    items: Sequence[dict[str, Any]],
    *,
    course: str | None,
    source_type: str,
    source_id: int | None = None,
) -> int:
    """把模型抽出的习惯候选写成事件（不直接改结论表）。"""

    n = 0
    for item in items:
        dimension = _check_dimension(str(item.get("dimension") or ""))
        key = str(item.get("key") or "").strip()
        value = str(item.get("value") or "").strip()
        if not key or not value:
            continue
        payload = {
            "dimension": dimension,
            "key": key,
            "value": value,
            "course": _norm_course(course),
            "context": item.get("context"),
            "snippet": (str(item.get("snippet") or ""))[:80] or None,
            "sourceType": source_type,
            "sourceId": source_id,
        }
        store.event("habit_inferred", ref_type=source_type, ref_id=source_id, payload=payload)
        n += 1
    return n


def record_rejected(
    store: Store,
    *,
    dimension: str,
    key: str,
    course: str | None = None,
    context: str | None = None,
    reason: str | None = None,
) -> int:
    payload = {
        "dimension": _check_dimension(dimension),
        "key": key,
        "course": _norm_course(course),
        "context": context,
        "reason": reason,
    }
    return store.event("habit_rejected", ref_type="habit", payload=payload)


def record_confirmed(
    store: Store,
    *,
    dimension: str,
    key: str,
    course: str | None = None,
    context: str | None = None,
) -> int:
    payload = {
        "dimension": _check_dimension(dimension),
        "key": key,
        "course": _norm_course(course),
        "context": context,
    }
    return store.event("habit_confirmed", ref_type="habit", payload=payload)


# ───────────────────────── 重算 ─────────────────────────


def _events(store: Store) -> list[dict[str, Any]]:
    rows = store.q(
        """SELECT id, type, payload FROM event
           WHERE type IN ('habit_inferred','habit_rejected','habit_confirmed')
           ORDER BY id"""
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        try:
            payload = json.loads(r["payload"] or "{}")
        except json.JSONDecodeError:
            payload = {}
        out.append({"id": int(r["id"]), "type": r["type"], "payload": payload})
    return out


def rebuild_habits(store: Store, course: str | None = None) -> dict[str, int]:
    """从事件流重放重建结论表；幂等，同一事件流重算两次结果一致。"""

    events = _events(store)
    if course is not None:
        wanted = _norm_course(course)
        events = [
            e for e in events if _norm_course((e["payload"] or {}).get("course")) == wanted
        ]
        groups = {wanted: events}
    else:
        groups = {}
        for e in events:
            c = _norm_course((e["payload"] or {}).get("course"))
            groups.setdefault(c, []).append(e)

    totals = {"habits": 0, "evidence": 0}
    for c, evs in groups.items():
        target = store.habit_db(c)
        r = _rebuild_one(target, evs, c)
        totals["habits"] += r["habits"]
        totals["evidence"] += r["evidence"]
    return totals


def _rebuild_one(conn, events: list[dict[str, Any]], course: str | None) -> dict[str, int]:
    groups: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    for ev in events:
        p = ev["payload"] or {}
        dimension, key = p.get("dimension"), p.get("key")
        if not dimension or not key:
            continue
        gk = (dimension, key, p.get("course") or "", p.get("context") or "")
        g = groups.setdefault(
            gk, {"payload": p, "evidence": [], "rejected": False, "confirmed": False}
        )
        if ev["type"] == "habit_inferred":
            sig = (p.get("sourceType"), p.get("sourceId"))
            if sig not in [(e[0], e[1]) for e in g["evidence"]]:
                g["evidence"].append((sig[0], sig[1], p.get("snippet")))
            g["payload"] = {**g["payload"], "value": p.get("value")}
        elif ev["type"] == "habit_rejected":
            g["rejected"] = True
        elif ev["type"] == "habit_confirmed":
            g["confirmed"] = True

    # 只清「模型推断」那部分；用户自述与用户证据必须保留
    if course:
        conn.execute("DELETE FROM habit_evidence WHERE source_type <> 'user'")
        conn.execute("DELETE FROM habit WHERE source <> 'manual'")
    else:
        conn.execute(
            """DELETE FROM habit_evidence WHERE source_type <> 'user'
               AND habit_id IN (SELECT id FROM habit WHERE course_code IS NULL)"""
        )
        conn.execute("DELETE FROM habit WHERE source <> 'manual' AND course_code IS NULL")

    has_manual = conn.cursor()
    manual_sql = """SELECT 1 FROM habit
           WHERE source='manual' AND dimension = ? AND key = ?
             AND COALESCE(course_code,'') = COALESCE(?,'')
             AND COALESCE(context,'') = COALESCE(?,'')"""
    n_habits = 0
    n_evidence = 0
    for (dimension, key, gcourse, context), g in groups.items():
        payload = g["payload"]
        if has_manual.execute(manual_sql, (dimension, key, gcourse or None, context or None)).fetchone():
            continue
        n = len(g["evidence"])
        confidence = min(CONFIDENCE_MAX, CONFIDENCE_MIN + CONFIDENCE_STEP * n)
        status = "rejected" if g["rejected"] else "active"
        cur = conn.execute(
            """INSERT INTO habit
                 (dimension, key, value, course_code, context, confidence, evidence_count, status, source)
               VALUES (?,?,?,?,?,?,?,?,'model')""",
            (dimension, key, payload.get("value") or "", gcourse or None, context or None, confidence, n, status),
        )
        hid = int(cur.lastrowid)
        n_habits += 1
        for source_type, source_id, snippet in g["evidence"]:
            conn.execute(
                """INSERT INTO habit_evidence (habit_id, source_type, source_id, snippet, weight)
                   VALUES (?,?,?,?,1.0)""",
                (hid, source_type, source_id, snippet),
            )
            n_evidence += 1
    conn.commit()
    return {"habits": n_habits, "evidence": n_evidence}


# ───────────────────────── 用户自述 ─────────────────────────


def add_manual(
    store: Store,
    *,
    dimension: str,
    key: str,
    value: str,
    course: str | None = None,
    context: str | None = None,
) -> int:
    d = _check_dimension(dimension)
    k = (key or "").strip()
    v = (value or "").strip()
    if not k:
        raise ValueError("key 不能为空")
    if not v:
        raise ValueError("value 不能为空")
    if len(k) > 80 or len(v) > 400:
        raise ValueError("内容太长（key≤80，value≤400）")

    c = _norm_course(course)
    conn = store.habit_db(c)
    row = conn.execute(
        """SELECT id FROM habit WHERE source='manual' AND dimension=? AND key=?
             AND COALESCE(course_code,'') = COALESCE(?,'')
             AND COALESCE(context,'') = COALESCE(?,'')""",
        (d, k, c, context),
    ).fetchone()
    if row:
        hid = int(row["id"])
        conn.execute(
            """UPDATE habit SET value=?, confidence=1, status='active', source='manual',
                 evidence_count=1, updated_at=datetime('now') WHERE id=?""",
            (v, hid),
        )
    else:
        cur = conn.execute(
            """INSERT INTO habit
                 (dimension, key, value, course_code, context, confidence, evidence_count, status, source)
               VALUES (?,?,?,?,?,1,1,'active','manual')""",
            (d, k, v, c, context),
        )
        hid = int(cur.lastrowid)
    conn.execute("DELETE FROM habit_evidence WHERE habit_id = ? AND source_type = 'user'", (hid,))
    conn.execute(
        """INSERT INTO habit_evidence (habit_id, source_type, source_id, snippet, weight)
           VALUES (?, 'user', NULL, ?, 1.0)""",
        (hid, f"用户自述：{v[:120]}"),
    )
    conn.commit()
    return hid


def delete_manual(store: Store, habit_id: int, course: str | None = None) -> bool:
    conn = store.habit_db(course)
    row = conn.execute("SELECT id, source FROM habit WHERE id = ?", (habit_id,)).fetchone()
    if row is None or row["source"] != "manual":
        return False
    conn.execute("DELETE FROM habit_evidence WHERE habit_id = ?", (habit_id,))
    conn.execute("DELETE FROM habit WHERE id = ?", (habit_id,))
    conn.commit()
    return True


# ───────────────────────── 读 ─────────────────────────


def list_habits(
    store: Store,
    *,
    course: str | None = None,
    dimensions: Iterable[str] | None = None,
    active_only: bool = True,
    manual_only: bool = False,
) -> list[dict[str, Any]]:
    """读「个人共用 + 指定科目」；不给科目就读全部已登记科目。"""

    out: list[dict[str, Any]] = []
    dims = list(dimensions) if dimensions else None

    def fetch(conn, where_course: str | None, params: tuple = ()) -> None:
        sql = "SELECT * FROM habit"
        conds: list[str] = []
        args: list[Any] = list(params)
        if where_course is not None:
            conds.append("COALESCE(course_code,'') = ?")
            args.append(where_course)
        if active_only:
            conds.append("status = 'active'")
        if manual_only:
            conds.append("source = 'manual'")
        if dims:
            conds.append(f"dimension IN ({','.join('?' for _ in dims)})")
            args.extend(dims)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY dimension, confidence DESC"
        for r in conn.execute(sql, args).fetchall():
            out.append(dict(r))

    fetch(store.conn, "")
    if course:
        code = _norm_course(course) or ""
        fetch(store.subject_db(code), None, ())
    else:
        codes = [r["course_code"] for r in store.q("SELECT course_code FROM subject ORDER BY course_code")]
        for code in codes:
            fetch(store.subject_db(code), None, ())
    return out
