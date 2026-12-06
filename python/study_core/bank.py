"""题库检索：解题前先问「题库里有没有这道题、有没有标准答案」。

题库本体是 textbook.db 里 `textbook.title = 题库名` 的那批 chunk（构建时按题切分），
复用 chunk_vec，不需要新表。对应 TS 的 `src/rag/bank.ts`。
"""

from __future__ import annotations

import os
import re
import sqlite3

from .retrieval import blob_to_vec, cosine

BANK_TITLE = os.environ.get("QUESTION_BANK_NAME") or "清华题库"
HIT_COSINE = 0.9
SIMILAR_COSINE = 0.8

KIND_LABEL = {
    "choice": "选择题",
    "fill": "填空题",
    "calc": "计算题",
    "unknown": "题型未知",
}

_QNO_RE = re.compile(r"^\s*\d+\s*[．.、]\s*(\d{3,4})\s*[：:]\s*")
_ANSWER_RE = re.compile(r"(?:^|\s)(?:解|答)\s*[：:]")


def kind_label(kind: str) -> str:
    return KIND_LABEL.get(kind, KIND_LABEL["unknown"])


def detect_kind(text: str) -> str:
    if re.search(r"_{3,}|＿{2,}", text):
        return "fill"
    if re.search(r"[（(]\s*[A-EＡ-Ｅ]\s*[)）]", text):
        return "choice"
    if re.search(r"解\s*[：:]|答\s*[：:]", text):
        return "calc"
    return "unknown"


def parse_bank_question(text: str, chunk_id: int = 0, chapter: str = "") -> dict:
    m = _QNO_RE.match(text)
    qno = m.group(1) if m else None
    body = _QNO_RE.sub("", text, count=1).strip()

    answer: str | None = None
    hit = _ANSWER_RE.search(body)
    if hit:
        cut = hit.start()
        answer = body[cut + len(hit.group(0)) :].strip() or None
        body = body[:cut].strip()
    if answer is not None and len(answer) < 20:
        answer = None
    return {
        "chunk_id": chunk_id,
        "qno": qno,
        "kind": detect_kind(text),
        "chapter": chapter,
        "stem": body,
        "answer": answer,
    }


def classify_score(score: float) -> str:
    if score >= HIT_COSINE:
        return "same"
    if score >= SIMILAR_COSINE:
        return "close"
    return "none"


def _empty(reason: str, total: int = 0) -> dict:
    return {
        "verdict": "none",
        "hit": False,
        "score": 0.0,
        "question": None,
        "total": total,
        "reason": reason,
    }


_CACHE: dict[str, dict] = {}


def load_index(conn: sqlite3.Connection, cache_key: str | None = None) -> dict:
    key = cache_key or str(id(conn))
    if key in _CACHE:
        return _CACHE[key]
    rows = conn.execute(
        """SELECT c.id, c.text, ch.title AS chapter
           FROM chunk c
           JOIN textbook tb ON tb.id = c.textbook_id
           LEFT JOIN chapter ch ON ch.id = c.chapter_id
           WHERE tb.title = ?
           ORDER BY c.id""",
        (BANK_TITLE,),
    ).fetchall()
    questions = []
    vecs = {}
    for r in rows:
        q = parse_bank_question(r["text"], int(r["id"]), r["chapter"] or "未分章")
        if len(q["stem"]) < 15 and q["answer"] is None:
            continue
        questions.append(q)
        v = conn.execute(
            "SELECT dim, vec FROM chunk_vec WHERE chunk_id = ?", (int(r["id"]),)
        ).fetchone()
        if v:
            vecs[int(r["id"])] = blob_to_vec(v["vec"], int(v["dim"]))
    index = {"questions": questions, "vecs": vecs}
    _CACHE[key] = index
    return index


def lookup_bank(
    conn: sqlite3.Connection, question: str, qv: list[float] | None, cache_key: str | None = None
) -> dict:
    q = question.strip()
    if len(q) < 6:
        return _empty("题目太短，无法检索")
    try:
        index = load_index(conn, cache_key)
    except sqlite3.Error as e:
        return _empty(f"教材库打不开：{e}")
    if not index["questions"]:
        return _empty(f"题库为空（textbook.title = {BANK_TITLE}）")
    if not index["vecs"]:
        return _empty("题库没有向量，无法按语义比对", len(index["questions"]))
    if qv is None:
        return _empty("没有查询向量", len(index["questions"]))

    best_id, best_score = None, -1.0
    for cid, vec in index["vecs"].items():
        score = cosine(qv, vec)
        if score > best_score:
            best_id, best_score = cid, score
    question_row = next((x for x in index["questions"] if x["chunk_id"] == best_id), None)
    verdict = classify_score(best_score)
    return {
        "verdict": verdict,
        "hit": verdict == "same",
        "score": round(best_score, 4),
        "question": question_row,
        "total": len(index["questions"]),
        "reason": "" if verdict != "none" else "题库里没有足够相似的题",
    }


def bank_prompt_block(lookup: dict) -> str:
    q = lookup.get("question")
    note = "（题库原文由 docx 提取，公式与插图位置为空，空处不代表内容缺失）"
    if not q or lookup["verdict"] == "none":
        return (
            f"未命中。题库（{lookup['total']} 题）中没有找到与本题足够相似的题目，"
            "本题由你独立求解。"
        )
    head = (
        f"题号 {q.get('qno') or '（无）'}，{kind_label(q['kind'])}，"
        f"所属 {q['chapter']}，相似度 {lookup['score']:.3f}"
    )
    stem = q["stem"] or "（题库只存了解答，无题干）"
    if lookup["verdict"] == "close":
        ans = (
            f"\n题库解答（供参考，可能对应另一道题）：\n{q['answer']}"
            if q["answer"]
            else "\n题库中这道相似题没有答案。"
        )
        return "\n".join(
            [
                f"相似但未确认同题：{head}",
                "题库里有一道高度相似的题，但不确认与用户给的是同一道。",
                f"题库原文：\n{stem}",
                ans,
                "请自行核对是否同一道：是同一道才采用题库答案，不是则独立求解并说明差异。",
                note,
            ]
        )
    if q["answer"]:
        return "\n".join(
            [
                f"命中且有答案：{head}",
                f"题库原文：\n{stem}",
                f"题库解答：\n{q['answer']}",
                note,
            ]
        )
    return "\n".join(
        [
            f"命中但题库无答案：{head}",
            f"题库原文：\n{stem}",
            "题库收录了这道题，但没有提供标准答案，本题由你独立求解。",
            note,
        ]
    )


def bank_size(conn: sqlite3.Connection, cache_key: str | None = None) -> int:
    try:
        return len(load_index(conn, cache_key)["questions"])
    except sqlite3.Error:
        return 0
