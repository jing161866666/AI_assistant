"""对话落库：解题 / 批改的输入输出进 conversation + message，另存结构化 meta 到 event。

对应 TS 的 `src/memory/conversation.ts`：
- 一个科目一天一条 conversation；
- message 存人能读的原文；
- 结构化字段（判定/题库/引用数）放 event.payload，刷新后靠它恢复。
"""

from __future__ import annotations

import json
from datetime import date

TURN_KINDS = ("solve", "grade", "ask")


def ensure_conversation(store, course: str) -> int:
    code = course.strip().upper()
    today = date.today().isoformat()
    row = store.one(
        """SELECT id FROM conversation
           WHERE course_code = ? AND date(created_at) = ?
           ORDER BY id DESC LIMIT 1""",
        (code, today),
    )
    if row:
        return int(row["id"])
    return store.x(
        "INSERT INTO conversation (title, course_code) VALUES (?,?)", (f"{today} · {code}", code)
    )


def _user_text(question: str, student_input: str | None) -> str:
    parts = [f"【题目】\n{question.strip()}"]
    if (student_input or "").strip():
        parts.append(f"【我的作答 / 过程】\n{student_input.strip()}")
    return "\n\n".join(parts)


def save_turn(
    store,
    *,
    course: str,
    kind: str,
    question: str,
    answer: str,
    student_input: str | None = None,
    detail: str | None = None,
    source: str | None = None,
    qno: str | None = None,
    model: str | None = None,
    ms: int | None = None,
    citations: int | None = None,
    grade: dict | None = None,
    bank: dict | None = None,
) -> dict[str, int]:
    if kind not in TURN_KINDS:
        raise ValueError(f"未知 turn 类型：{kind}")
    conversation_id = ensure_conversation(store, course)
    user_id = store.x(
        "INSERT INTO message (conversation_id, role, content, model) VALUES (?,?,?,NULL)",
        (conversation_id, "user", _user_text(question, student_input)),
    )
    assistant_id = store.x(
        "INSERT INTO message (conversation_id, role, content, model) VALUES (?,?,?,?)",
        (conversation_id, "assistant", answer, model),
    )
    store.x("UPDATE conversation SET updated_at = datetime('now') WHERE id = ?", (conversation_id,))
    meta = {
        "course": course.strip().upper(),
        "kind": kind,
        "question": question,
        "studentInput": student_input,
        "detail": detail,
        "source": source,
        "qno": qno,
        "model": model,
        "ms": ms,
        "citations": citations,
        "grade": grade,
        "bank": bank,
        "answer_chars": len(answer),
    }
    store.event("turn", ref_type="message", ref_id=assistant_id, payload=meta)
    return {
        "conversationId": conversation_id,
        "userMessageId": user_id,
        "assistantMessageId": assistant_id,
    }


def get_turn(store, assistant_message_id: int) -> dict | None:
    msg = store.one("SELECT * FROM message WHERE id = ?", (assistant_message_id,))
    if msg is None:
        return None
    ev = store.one(
        "SELECT payload FROM event WHERE type='turn' AND ref_id = ? ORDER BY id DESC LIMIT 1",
        (assistant_message_id,),
    )
    try:
        meta = json.loads(ev["payload"]) if ev and ev["payload"] else {}
    except json.JSONDecodeError:
        meta = {}
    return {
        "conversationId": int(msg["conversation_id"]),
        "assistantMessageId": int(msg["id"]),
        "answer": msg["content"],
        "createdAt": msg["created_at"],
        "meta": meta,
    }


def list_turns(store, course: str, limit: int = 20) -> list[dict]:
    rows = store.q(
        """SELECT m.id FROM message m
           JOIN conversation c ON c.id = m.conversation_id
           WHERE c.course_code = ? AND m.role = 'assistant'
           ORDER BY m.id DESC LIMIT ?""",
        (course.strip().upper(), limit),
    )
    out = []
    for r in rows:
        turn = get_turn(store, int(r["id"]))
        if turn:
            out.append(turn)
    return out
