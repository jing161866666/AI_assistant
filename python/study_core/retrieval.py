"""检索：FTS5 + 向量 + RRF，对应 TS 版 `src/rag/search.ts`。

- 教材库只读打开（学生只下载，不在本地解析 PDF / 不本地算 embedding）；
- 中文按「二字词组」做短语匹配，ASCII 整词匹配 —— 与 TS 的切词规则一致；
- 章节门控（learned）按科目各用各的：未学章节的正文根本不进候选。
"""

from __future__ import annotations

import math
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

_CJK_ASCII = re.compile(r"[^\u4e00-\u9fa5a-zA-Z0-9]+")


@dataclass(slots=True)
class Hit:
    chunk_id: int
    text: str
    chapter: str = "未分章"
    textbook: str = "未知"
    page: int | None = None
    score: float = 0.0
    via: list[str] = field(default_factory=list)
    file: str | None = None


def open_textbook(path: str | Path) -> sqlite3.Connection:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"教材库不存在：{p}")
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _chapter_clause(learned: set[int] | None, alias: str = "ch") -> tuple[str, list[int]]:
    """门控：None=不过滤；空集合=只放行题库切片（chapter_no 为空）；非空=已学章节+题库。"""

    if learned is None:
        return "", []
    ids = sorted(n for n in learned if isinstance(n, int) and n > 0)[:200]
    if not ids:
        return f" AND {alias}.chapter_no IS NULL", []
    marks = ",".join("?" for _ in ids)
    return f" AND ({alias}.chapter_no IS NULL OR {alias}.chapter_no IN ({marks}))", ids


def fts_terms(query: str) -> list[str]:
    terms: list[str] = []
    for word in _CJK_ASCII.sub(" ", query).split():
        if not word:
            continue
        if re.fullmatch(r"[a-zA-Z0-9]+", word):
            terms.append(f'"{word}"')
            continue
        for i in range(len(word) - 1):
            terms.append(f'"{word[i : i + 2]}"')
    out: list[str] = []
    for t in terms:
        if t not in out:
            out.append(t)
    return out[:40]


def fts_search(
    conn: sqlite3.Connection,
    query: str,
    k: int = 8,
    learned: set[int] | None = None,
    *,
    file: str | None = None,
) -> list[Hit]:
    terms = fts_terms(query)
    if not terms:
        return []
    gate, params = _chapter_clause(learned)
    sql = (
        """SELECT c.id, c.text, c.page_from, ch.title AS chapter, ch.chapter_no,
                  tb.title AS textbook, bm25(chunk_fts) AS bm
           FROM chunk_fts
           JOIN chunk c ON c.id = chunk_fts.rowid
           LEFT JOIN chapter ch ON ch.id = c.chapter_id
           LEFT JOIN textbook tb ON tb.id = c.textbook_id
           WHERE chunk_fts MATCH ?"""
        + gate
        + " ORDER BY bm LIMIT ?"
    )
    try:
        rows = conn.execute(sql, (" OR ".join(terms), *params, k)).fetchall()
    except sqlite3.Error:
        return []
    return [
        Hit(
            chunk_id=int(r["id"]),
            text=r["text"],
            chapter=r["chapter"] or "未分章",
            textbook=r["textbook"] or "未知",
            page=r["page_from"],
            score=1 / (i + 1),
            via=["全文"],
            file=file,
        )
        for i, r in enumerate(rows)
    ]


def blob_to_vec(blob: bytes, dim: int) -> list[float]:
    import struct

    return list(struct.unpack(f"<{dim}f", blob))


_WORD = re.compile(r"[\u4e00-\u9fa5]{2,}|[a-zA-Z0-9]{2,}")


def query_words(query: str) -> list[str]:
    """完整词（不是二字窗口）：留给 LIKE 兜底用。"""

    out: list[str] = []
    for w in _WORD.findall(query):
        if w not in out:
            out.append(w)
    return out[:8]


def substring_search(
    conn: sqlite3.Connection,
    query: str,
    k: int = 8,
    learned: set[int] | None = None,
    *,
    file: str | None = None,
) -> list[Hit]:
    """LIKE 子串兜底。

    FTS5 的 unicode61 会把一整段连续中文当成一个 token（实测「薄膜干涉的…」查不到「干涉」），
    只靠 phrase 匹配会漏掉大量中文正文；这里按完整词做子串匹配补召回。
    """

    words = query_words(query)
    if not words:
        return []
    gate, params = _chapter_clause(learned)
    seen: dict[int, Hit] = {}
    for w in words:
        rows = conn.execute(
            """SELECT c.id, c.text, c.page_from, ch.title AS chapter, ch.chapter_no,
                      tb.title AS textbook
               FROM chunk c
               LEFT JOIN chapter ch ON ch.id = c.chapter_id
               LEFT JOIN textbook tb ON tb.id = c.textbook_id
               WHERE c.text LIKE ?"""
            + gate
            + " ORDER BY c.id LIMIT ?",
            (f"%{w}%", *params, k * 3),
        ).fetchall()
        for i, r in enumerate(rows):
            if int(r["id"]) in seen:
                continue
            seen[int(r["id"])] = Hit(
                chunk_id=int(r["id"]),
                text=r["text"],
                chapter=r["chapter"] or "未分章",
                textbook=r["textbook"] or "未知",
                page=r["page_from"],
                score=round(1 / (i + 1), 4),
                via=["子串"],
                file=file,
            )
    return list(seen.values())[:k]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return sum(x * y for x, y in zip(a, b)) / (na * nb)


def vec_search(
    conn: sqlite3.Connection,
    qv: Sequence[float],
    k: int = 8,
    learned: set[int] | None = None,
    *,
    file: str | None = None,
) -> list[Hit]:
    gate, params = _chapter_clause(learned)
    rows = conn.execute(
        """SELECT c.id, c.text, c.page_from, ch.title AS chapter, ch.chapter_no,
                  tb.title AS textbook, v.dim, v.vec
           FROM chunk c
           JOIN chunk_vec v ON v.chunk_id = c.id
           LEFT JOIN chapter ch ON ch.id = c.chapter_id
           LEFT JOIN textbook tb ON tb.id = c.textbook_id
           WHERE 1=1"""
        + gate,
        params,
    ).fetchall()

    scored: list[tuple[float, sqlite3.Row]] = []
    for r in rows:
        s = cosine(qv, blob_to_vec(r["vec"], int(r["dim"])))
        scored.append((s, r))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [
        Hit(
            chunk_id=int(r["id"]),
            text=r["text"],
            chapter=r["chapter"] or "未分章",
            textbook=r["textbook"] or "未知",
            page=r["page_from"],
            score=round(s, 4),
            via=["向量"],
            file=file,
        )
        for s, r in scored[:k]
    ]


def _hit_dict(h: Hit) -> dict[str, Any]:
    return {
        "chunk_id": h.chunk_id,
        "text": h.text,
        "chapter": h.chapter,
        "textbook": h.textbook,
        "page": h.page,
        "score": h.score,
        "via": list(h.via),
        "file": h.file,
    }


def fuse_many(lists: Sequence[tuple[str, Sequence[Hit]]], k: int = 8) -> list[Hit]:
    """多路 RRF：只看名次，不比较原始分数。"""

    acc: dict[int, dict[str, Any]] = {}
    for tag, hits in lists:
        for i, h in enumerate(hits):
            gain = 1 / (60 + i + 1)
            cur = acc.get(h.chunk_id)
            if cur:
                cur["rrf"] += gain
                if tag not in cur["via"]:
                    cur["via"].append(tag)
            else:
                acc[h.chunk_id] = {**_hit_dict(h), "via": [tag], "rrf": gain}
    out: list[Hit] = []
    for d in sorted(acc.values(), key=lambda x: x["rrf"], reverse=True)[:k]:
        d = dict(d)
        d["score"] = round(d.pop("rrf"), 5)
        out.append(Hit(**d))
    return out


def fuse(a: Sequence[Hit], b: Sequence[Hit], k: int = 8) -> list[Hit]:
    return fuse_many([("全文", a), ("向量", b)], k)


def retrieve(
    conn: sqlite3.Connection,
    query: str,
    qv: Sequence[float] | None,
    k: int = 6,
    learned: set[int] | None = None,
    *,
    file: str | None = None,
) -> list[Hit]:
    lex = fts_search(conn, query, k * 3, learned, file=file)
    sub = substring_search(conn, query, k * 3, learned, file=file)
    sem = vec_search(conn, qv, k * 3, learned, file=file) if qv is not None else []
    fused = fuse_many([("全文", lex), ("子串", sub), ("向量", sem)], k * 3)
    if not fused:
        return []
    if qv is None:
        return fused[:k]
    # 融合后按查询余弦重排：RRF 只反映「多路都靠前」，不反映语义接近程度
    reranked: list[Hit] = []
    for h in fused:
        row = conn.execute("SELECT dim, vec FROM chunk_vec WHERE chunk_id = ?", (h.chunk_id,)).fetchone()
        h.score = round(cosine(qv, blob_to_vec(row["vec"], int(row["dim"]))), 4) if row else 0.0
        reranked.append(h)
    reranked.sort(key=lambda x: x.score, reverse=True)
    return reranked[:k]


def merge_course_hits(lists: Sequence[Sequence[Hit]], k: int) -> list[Hit]:
    """跨库合并：去重键是 `file#chunk_id`（chunk_id 只在单库内唯一）。"""

    acc: dict[str, dict[str, Any]] = {}
    for hits in lists:
        for i, h in enumerate(hits):
            key = f"{h.file or ''}#{h.chunk_id}"
            gain = 1 / (60 + i + 1)
            cur = acc.get(key)
            if cur:
                cur["rrf"] += gain
                if "跨库" not in cur["via"]:
                    cur["via"].append("跨库")
            else:
                acc[key] = {**_hit_dict(h), "rrf": gain}
    out: list[Hit] = []
    for d in sorted(acc.values(), key=lambda x: x["rrf"], reverse=True)[:k]:
        d = dict(d)
        d["score"] = round(d.pop("rrf"), 5)
        out.append(Hit(**d))
    return out


def textbook_info(conn: sqlite3.Connection) -> dict[str, Any]:
    try:
        n = int(conn.execute("SELECT COUNT(*) AS c FROM chunk").fetchone()["c"])
        row = conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()
        return {"ok": True, "chunks": n, "version": row["value"] if row else ""}
    except sqlite3.Error:
        return {"ok": False, "chunks": 0, "version": ""}
