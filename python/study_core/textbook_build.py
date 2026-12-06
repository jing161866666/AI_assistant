"""教材库构建：`课程/<简称>/` → `data/textbook/course-<code>.db`（只读教材库）。

对应 TS 的 `scripts/build-course.ts` + `src/course/chapter-split.ts` + `corpus.ts`：
- 章号从正文 §N.M 恢复，章名取目录行；没有小节号时按「第N章」标题；再不行按文件名；
- 切片按段落 ~700 字；
- 向量化走 OpenAI 兼容 embedding（EMBED_MODEL / EMBED_DIM）；
- 先写 `.building` 临时库，成功后再替换正式库（中途失败不会毁掉旧库）。

运行：
    python -m study_core.cli build-course --course 人智导论 --code AI
    python -m study_core.cli build-course --course 人智导论 --code AI --dry-run
    python -m study_core.cli build-course --course 人智导论 --code AI --no-embed
"""

from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path
from typing import Callable, Iterable

TEXTBOOK_SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS course (
  code        TEXT PRIMARY KEY,
  name        TEXT NOT NULL,
  school      TEXT,
  term        TEXT,
  credits     REAL,
  description TEXT
);

CREATE TABLE IF NOT EXISTS textbook (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  course_code TEXT NOT NULL REFERENCES course(code) ON DELETE CASCADE,
  title       TEXT NOT NULL,
  authors     TEXT,
  publisher   TEXT,
  edition     TEXT,
  isbn        TEXT,
  total_pages INTEGER,
  source_file TEXT
);
CREATE INDEX IF NOT EXISTS idx_textbook_course ON textbook(course_code);

CREATE TABLE IF NOT EXISTS chapter (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  textbook_id INTEGER NOT NULL REFERENCES textbook(id) ON DELETE CASCADE,
  parent_id   INTEGER REFERENCES chapter(id) ON DELETE CASCADE,
  level       INTEGER NOT NULL DEFAULT 1,
  seq         INTEGER NOT NULL,
  title       TEXT NOT NULL,
  page_start  INTEGER,
  page_end    INTEGER,
  chapter_no  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_chapter_tb   ON chapter(textbook_id);
CREATE INDEX IF NOT EXISTS idx_chapter_tree ON chapter(parent_id);

CREATE TABLE IF NOT EXISTS chunk (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  textbook_id INTEGER NOT NULL REFERENCES textbook(id) ON DELETE CASCADE,
  chapter_id INTEGER REFERENCES chapter(id) ON DELETE SET NULL,
  seq        INTEGER NOT NULL,
  page_from  INTEGER,
  page_to    INTEGER,
  text       TEXT NOT NULL,
  n_chars    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunk_tb      ON chunk(textbook_id);
CREATE INDEX IF NOT EXISTS idx_chunk_chapter ON chunk(chapter_id);

CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(
  text,
  tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS chunk_vec (
  chunk_id INTEGER PRIMARY KEY REFERENCES chunk(id) ON DELETE CASCADE,
  dim      INTEGER NOT NULL,
  vec      BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_point (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  course_code TEXT NOT NULL REFERENCES course(code) ON DELETE CASCADE,
  code        TEXT NOT NULL,
  name        TEXT NOT NULL,
  aliases     TEXT,
  chapter_id  INTEGER REFERENCES chapter(id) ON DELETE SET NULL,
  difficulty  INTEGER DEFAULT 3,
  UNIQUE(course_code, code)
);
CREATE INDEX IF NOT EXISTS idx_kp_chapter ON knowledge_point(chapter_id);

CREATE TABLE IF NOT EXISTS kp_chunk (
  kp_id    INTEGER NOT NULL REFERENCES knowledge_point(id) ON DELETE CASCADE,
  chunk_id INTEGER NOT NULL REFERENCES chunk(id) ON DELETE CASCADE,
  weight   REAL NOT NULL DEFAULT 1.0,
  PRIMARY KEY (kp_id, chunk_id)
);

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

KIND_DIRS = {"教材": "textbook", "课件": "slides", "参考书": "reference", "题库": "bank"}
KIND_LABEL = {"textbook": "教材", "slides": "课件", "reference": "参考书", "bank": "题库"}
TEXT_EXT = {".docx", ".pdf", ".md", ".txt", ".pptx"}
LEGACY_EXT = {".doc", ".ppt"}

BANK_TITLE = os.environ.get("QUESTION_BANK_NAME") or "清华题库"


# ───────────────────────── 章切分（纯函数） ─────────────────────────

CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
CHAPTER_RE = re.compile(r"^\s*第\s*([一二两三四五六七八九十百零0-9]+)\s*章\s*(.*)$")
SECTION_RE = re.compile(r"^\s*§\s*([0-9]{1,2})\s*[.．]\s*([0-9]{1,2})")
TOC_LINE_RE = re.compile(r"(\t|\s{2,})[\s.]*\d{1,4}\s*$")


def cn_number(raw: str) -> int | None:
    s = re.sub(r"\s+", "", raw)
    if s.isdigit():
        return int(s)
    total = 0
    cur = 0
    for ch in s:
        if ch == "十":
            total += (cur or 1) * 10
            cur = 0
        elif ch == "百":
            total += (cur or 1) * 100
            cur = 0
        elif ch in CN_DIGIT:
            cur = CN_DIGIT[ch]
        else:
            return None
    return total + cur


def _chapter_titles(lines: list[str]) -> dict[int, str]:
    titles: dict[int, str] = {}
    for line in lines:
        m = CHAPTER_RE.match(line.strip())
        if not m:
            continue
        no = cn_number(m.group(1))
        if no is None:
            continue
        title = TOC_LINE_RE.sub("", m.group(2))
        title = re.sub(r"[\t.\s]+$", "", title)
        title = re.sub(r"\s+", "", title).strip()
        good = bool(re.search(r"[\u4e00-\u9fa5]{2,}", title))
        cur = titles.get(no)
        if not cur or (good and len(cur) < len(title)):
            titles[no] = title
    return titles


def split_chapters(text: str) -> list[dict]:
    """返回 [{no,title,text}]，按章号排序；识别不到章返回空。"""

    lines = text.replace("\r", "").split("\n")
    titles = _chapter_titles(lines)

    marks: list[tuple[int, int]] = []
    for i, line in enumerate(lines):
        m = SECTION_RE.match(line.strip())
        if not m:
            continue
        if TOC_LINE_RE.search(line):
            continue
        no = int(m.group(1))
        if 1 <= no <= 99:
            marks.append((i, no))
    if len({no for _, no in marks}) >= 2:
        by_chapter: dict[int, list[str]] = {}
        for idx, (start, no) in enumerate(marks):
            end = marks[idx + 1][0] if idx + 1 < len(marks) else len(lines)
            body = "\n".join(lines[start:end]).strip()
            by_chapter.setdefault(no, []).append(body)
        out = []
        for no in sorted(by_chapter):
            body = "\n\n".join(by_chapter[no]).strip()
            if len(body) < 120:
                continue
            out.append({"no": no, "title": titles.get(no) or f"第{no}章", "text": body})
        if len(out) >= 2:
            return out

    chapter_marks: list[tuple[int, int, str]] = []
    for i, line in enumerate(lines):
        m = CHAPTER_RE.match(line.strip())
        if not m:
            continue
        no = cn_number(m.group(1))
        if no is None or not (1 <= no <= 99):
            continue
        title = titles.get(no) or re.sub(r"[\t.．…\s]+\d*\s*$", "", m.group(2)).strip()
        chapter_marks.append((i, no, title or f"第{no}章"))
    if not chapter_marks:
        return []

    best: dict[int, dict] = {}
    for idx, (start, no, title) in enumerate(chapter_marks):
        end = chapter_marks[idx + 1][0] if idx + 1 < len(chapter_marks) else len(lines)
        body = "\n".join(lines[start:end]).strip()
        cur = best.get(no)
        if not cur or len(body) > len(cur["text"]):
            best[no] = {"no": no, "title": titles.get(no) or title, "text": body}
    return [best[no] for no in sorted(best)]


def chunk_text(text: str, max_len: int = 700, *, min_final: int = 120) -> list[str]:
    paras = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n+", text)]
    paras = [p for p in paras if p]
    out: list[str] = []
    buf = ""
    for p in paras:
        if len(buf) + len(p) + 1 > max_len and len(buf) >= 200:
            out.append(buf)
            buf = ""
        buf = f"{buf}\n{p}" if buf else p
        if len(buf) >= max_len * 2:
            out.append(buf)
            buf = ""
    if len(buf) >= min_final:
        out.append(buf)
    return out


_BANK_QNO_LINE = re.compile(r"(?m)^\s*\d+\s*[．.、]\s*\d{3,4}\s*[：:]")


def split_bank_questions(text: str) -> list[str]:
    """题库按「1．0148：」这样的题号切块；切不出来就退回普通切片。"""

    starts = [m.start() for m in _BANK_QNO_LINE.finditer(text)]
    if not starts:
        return chunk_text(text, min_final=10)
    blocks = []
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(text)
        block = text[start:end].strip()
        if block:
            blocks.append(block)
    return blocks or chunk_text(text, min_final=10)


# ───────────────────────── 素材扫描与读文本 ─────────────────────────


def scan_folder(folder: Path) -> dict:
    files: list[dict] = []
    unsupported: list[dict] = []

    def walk(path: Path, kind: str | None) -> None:
        for entry in sorted(path.iterdir(), key=lambda p: str(p)):
            if entry.is_dir():
                walk(entry, KIND_DIRS.get(entry.name, kind))
                continue
            ext = entry.suffix.lower()
            item = {"kind": kind or "textbook", "path": entry, "name": entry.name, "ext": ext, "bytes": entry.stat().st_size}
            if ext in TEXT_EXT:
                files.append(item)
            elif ext in LEGACY_EXT:
                unsupported.append(item)

    walk(folder, None)
    by_kind: dict[str, int] = {k: 0 for k in KIND_LABEL}
    for f in files:
        by_kind[f["kind"]] += 1
    return {"folder": folder.name, "dir": folder, "files": files, "unsupported": unsupported, "has": {k: v > 0 for k, v in by_kind.items()}}


def read_material_text(item: dict) -> str:
    path: Path = item["path"]
    ext = item["ext"]
    if ext in (".md", ".txt"):
        return path.read_text(encoding="utf-8", errors="ignore")
    if ext == ".pdf":
        try:
            import pymupdf as fitz  # PyMuPDF ≥1.24
        except ImportError:  # pragma: no cover
            import fitz  # type: ignore[no-redef]

        doc = fitz.open(path)
        try:
            return "\n".join(page.get_text() for page in doc)
        finally:
            doc.close()
    if ext == ".docx":
        import docx

        d = docx.Document(str(path))
        parts = [p.text for p in d.paragraphs]
        for table in d.tables:
            for row in table.rows:
                parts.append(" | ".join(cell.text for cell in row.cells))
        return "\n".join(parts)
    if ext == ".pptx":
        from pptx import Presentation

        prs = Presentation(str(path))
        parts = []
        for slide in prs.slides:
            texts = [shape.text for shape in slide.shapes if hasattr(shape, "text") and shape.text.strip()]
            if texts:
                parts.append(" ".join(texts))
        return "\n".join(parts)
    raise ValueError(f"不支持的格式：{ext}")


def _guess_chapter_name(text: str) -> str:
    noise = re.compile(r"(Email|@|大学|学院|教授|讲师|作业|考试|复习|目录|课程简介)", re.I)
    for raw in re.split(r"\n+", text):
        s = re.sub(r"\s+", " ", raw).strip()
        s = re.sub(r"^第\s*\d+\s*章[\s:：、.-]*", "", s)
        if 3 <= len(s) <= 40 and not noise.search(s) and not re.fullmatch(r"[\d\s.、()-]+", s):
            return s[:24]
    return "（课件）"


def _chapter_from_filename(name: str) -> tuple[int | None, str | None]:
    m = re.search(r"第\s*(\d{1,2})\s*章[\s\-—_]*(.*)$", name)
    if not m:
        return None, None
    return int(m.group(1)), (m.group(2) or "").replace(".", "").strip()


def collect_chunks(materials: dict, *, display_name: str) -> tuple[list[dict], list[str], list[str]]:
    """返回 (chunks, skipped, notes)；chunk = {textbook, bank, chapter_no, chapter_title, seq, text}。"""

    chunks: list[dict] = []
    skipped: list[str] = []
    notes: list[str] = []
    files = materials["files"]

    textbook_files = sorted([f for f in files if f["kind"] == "textbook"], key=lambda f: str(f["path"]))
    if not textbook_files:
        textbook_files = sorted([f for f in files if f["kind"] == "slides"], key=lambda f: str(f["path"]))
        if textbook_files:
            notes.append("没有教材：改用课件作为章节来源")
    if not textbook_files:
        skipped.append("教材/ 里没有可抽字的文件（docx/pdf/md/txt/pptx）")

    used: set[Path] = set()
    seen_real: set[int] = set()
    for f in textbook_files:
        used.add(f["path"])
        try:
            text = read_material_text(f)
        except Exception as e:  # 坏文件不拖垮整次建库
            skipped.append(f"{f['name']} 读取失败：{e}")
            continue
        chapters = split_chapters(text)
        if chapters:
            seq = 0
            for ch in chapters:
                placeholder = bool(re.fullmatch(r"第\s*\d+\s*章", ch["title"].strip()))
                if placeholder and ch["no"] in seen_real:
                    notes.append(f"{f['name']}: 第{ch['no']}章 是重复占位章，跳过")
                    continue
                if not placeholder:
                    seen_real.add(ch["no"])
                for piece in chunk_text(ch["text"]):
                    chunks.append(
                        {
                            "textbook": f"教材·{Path(f['name']).stem}",
                            "bank": False,
                            "chapter_no": ch["no"],
                            "chapter_title": ch["title"],
                            "seq": seq,
                            "text": piece,
                        }
                    )
                    seq += 1
            notes.append(f"{f['name']}: 识别 {len(chapters)} 章 → {seq} 片")
        else:
            ch_no, ch_name = _chapter_from_filename(Path(f["name"]).stem)
            title = f"第{ch_no}章 {ch_name or _guess_chapter_name(text)}" if ch_no else "未分章"
            seq = 0
            for piece in chunk_text(text):
                chunks.append(
                    {
                        "textbook": f"教材·{Path(f['name']).stem}",
                        "bank": False,
                        "chapter_no": ch_no,
                        "chapter_title": title,
                        "seq": seq,
                        "text": piece,
                    }
                )
                seq += 1
            notes.append(f"{f['name']}: {'按文件名取第' + str(ch_no) + '章' if ch_no else '未识别到章标题'} → {seq} 片")

    if not any(c["chapter_no"] is not None for c in chunks):
        slide_files = sorted(
            [f for f in files if f["kind"] == "slides" and f["path"] not in used], key=lambda f: str(f["path"])
        )
        if slide_files:
            notes.append("教材未识别到章节：改用课件作为章节来源")
        for f in slide_files:
            used.add(f["path"])
            try:
                text = read_material_text(f)
            except Exception as e:
                skipped.append(f"{f['name']} 读取失败：{e}")
                continue
            ch_no, ch_name = _chapter_from_filename(Path(f["name"]).stem)
            title = f"第{ch_no}章 {ch_name or _guess_chapter_name(text)}" if ch_no else "未分章"
            seq = 0
            for piece in chunk_text(text):
                chunks.append(
                    {
                        "textbook": f"课件·{Path(f['name']).stem}",
                        "bank": False,
                        "chapter_no": ch_no,
                        "chapter_title": title,
                        "seq": seq,
                        "text": piece,
                    }
                )
                seq += 1

    extras = sorted(
        [f for f in files if f["kind"] in ("reference", "slides") and f["path"] not in used],
        key=lambda f: str(f["path"]),
    )
    for f in extras:
        try:
            text = read_material_text(f)
        except Exception as e:
            skipped.append(f"{f['name']} 读取失败：{e}")
            continue
        m = re.match(r"^ch\s*0*(\d{1,2})\b", Path(f["name"]).stem, re.I)
        ch_no = int(m.group(1)) if f["kind"] == "reference" and m else None
        seq = 0
        for piece in chunk_text(text):
            chunks.append(
                {
                    "textbook": f"{KIND_LABEL[f['kind']]}·{Path(f['name']).stem}",
                    "bank": False,
                    "chapter_no": ch_no,
                    "chapter_title": f"第{ch_no}章 参考书" if ch_no else KIND_LABEL[f["kind"]],
                    "seq": seq,
                    "text": piece,
                }
            )
            seq += 1

    # 题库：单独一本 textbook（title = QUESTION_BANK_NAME），章节号为空，不参与门控
    for f in [x for x in files if x["kind"] == "bank"]:
        try:
            text = read_material_text(f)
        except Exception as e:
            skipped.append(f"{f['name']} 读取失败：{e}")
            continue
        seq = 0
        for piece in split_bank_questions(text):
            chunks.append(
                {
                    "textbook": BANK_TITLE,
                    "bank": True,
                    "chapter_no": None,
                    "chapter_title": "题库",
                    "seq": seq,
                    "text": piece,
                }
            )
            seq += 1
    return chunks, skipped, notes


# ───────────────────────── 建库 ─────────────────────────


def build_course_db(
    *,
    course_dir: Path,
    code: str,
    name: str,
    out_dir: Path,
    embed: Callable[[list[str]], list[list[float]]] | None,
    dry_run: bool = False,
    learner_db: Path | None = None,
) -> dict:
    code = code.strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9_-]{1,15}", code):
        raise ValueError(f"--code 不合法：{code}（2–16 位，字母开头，如 PROB）")

    materials = scan_folder(course_dir)
    chunks, skipped, notes = collect_chunks(materials, display_name=name)

    if dry_run:
        return {
            "dry_run": True,
            "chunks": len(chunks),
            "chapters": len({c["chapter_no"] for c in chunks if c["chapter_no"] is not None}),
            "skipped": skipped,
            "notes": notes,
            "unsupported": [f["name"] for f in materials["unsupported"]],
        }

    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"course-{code.lower()}.db"
    work = Path(str(out_file) + ".building")
    for suffix in ("", "-wal", "-shm"):
        Path(str(work) + suffix).unlink(missing_ok=True)

    import sqlite3

    conn = sqlite3.connect(work)
    conn.row_factory = sqlite3.Row
    conn.executescript(TEXTBOOK_SCHEMA)
    conn.execute("PRAGMA journal_mode = WAL")
    now = time.strftime("%Y-%m-%d %H:%M")
    conn.execute(
        "INSERT INTO course (code, name, school, term, description) VALUES (?,?,?,?,?)",
        (code, name, "东南大学", "", f"由 课程/{course_dir.name}/ 建立"),
    )
    for k, v in (
        ("version", now),
        ("course_code", code),
        ("builder", "python study_core.textbook_build"),
        ("source_folder", course_dir.name),
        ("chunk_count", str(len(chunks))),
    ):
        conn.execute("INSERT INTO meta (key, value) VALUES (?,?)", (k, v))

    if not chunks:
        conn.commit()
        conn.close()
        _publish(work, out_file)
        return {"ok": True, "empty": True, "file": str(out_file), "chunks": 0, "skipped": skipped, "notes": notes}

    vectors: list[list[float]] = []
    if embed is not None:
        vectors = _embed_with_retry(embed, [c["text"] for c in chunks])

    course_tb = conn.execute(
        "INSERT INTO textbook (course_code, title, source_file) VALUES (?,?,?)",
        (code, f"{name}（课程资料）", f"课程/{course_dir.name}"),
    ).lastrowid
    bank_tb = None
    if any(c["bank"] for c in chunks):
        bank_tb = conn.execute(
            "INSERT INTO textbook (course_code, title, source_file) VALUES (?,?,?)",
            (code, BANK_TITLE, f"课程/{course_dir.name}"),
        ).lastrowid

    chapter_ids: dict[int, int] = {}
    for c in chunks:
        if c["bank"] or c["chapter_no"] is None or c["chapter_no"] in chapter_ids:
            continue
        cid = conn.execute(
            "INSERT INTO chapter (textbook_id, level, seq, title, chapter_no) VALUES (?,?,?,?,?)",
            (course_tb, 1, c["chapter_no"], c["chapter_title"], c["chapter_no"]),
        ).lastrowid
        chapter_ids[c["chapter_no"]] = int(cid)
    no_chapter = None
    if not any(c["bank"] for c in chunks) and any(c["chapter_no"] is None for c in chunks):
        no_chapter = int(
            conn.execute(
                "INSERT INTO chapter (textbook_id, level, seq, title, chapter_no) VALUES (?,?,?,?,NULL)",
                (course_tb, 1, 999, "参考书 / 课件（不参与门控）"),
            ).lastrowid
        )

    dim = len(vectors[0]) if vectors else 0
    for i, c in enumerate(chunks):
        tb = bank_tb if c["bank"] else course_tb
        ch_id = None if c["bank"] else (chapter_ids.get(c["chapter_no"]) if c["chapter_no"] is not None else no_chapter)
        cid = conn.execute(
            "INSERT INTO chunk (textbook_id, chapter_id, seq, page_from, page_to, text, n_chars) VALUES (?,?,?,?,?,?,?)",
            (tb, ch_id, c["seq"], None, None, c["text"], len(c["text"])),
        ).lastrowid
        conn.execute("INSERT INTO chunk_fts (rowid, text) VALUES (?,?)", (cid, c["text"]))
        if vectors:
            import struct

            conn.execute(
                "INSERT INTO chunk_vec (chunk_id, dim, vec) VALUES (?,?,?)",
                (cid, dim, struct.pack(f"<{dim}f", *vectors[i])),
            )

    for k, v in (
        ("embed_model", "python-embed"),
        ("embed_dim", str(dim)),
        ("chunk_count", str(len(chunks))),
    ):
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)", (k, v))
    conn.commit()
    conn.close()
    _publish(work, out_file)

    if learner_db is not None and learner_db.exists():
        try:
            from .db import open_store

            store = open_store(learner_db)
            try:
                store.x(
                    "UPDATE subject SET textbook_file = ?, textbook_ver = ?, updated_at = datetime('now') WHERE course_code = ?",
                    (out_file.name, now, code),
                )
                store.event("subject_rebound", ref_type="subject", payload={"course": code, "file": out_file.name})
            finally:
                store.close()
        except Exception:
            pass

    return {
        "ok": True,
        "file": str(out_file),
        "chunks": len(chunks),
        "chapters": len(chapter_ids),
        "vectors": len(vectors),
        "dim": dim,
        "skipped": skipped,
        "notes": notes,
    }


def _embed_with_retry(
    embed: Callable[[list[str]], list[list[float]]], texts: list[str], attempts: int = 3
) -> list[list[float]]:
    last: Exception | None = None
    for i in range(attempts):
        try:
            return embed(texts)
        except Exception as e:  # 网络抖动/限流：退避重试，仍失败就给人话
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(
        f"向量化失败（{last}）。可以先只建 FTS 库："
        "python -m study_core.cli build-course --course <简称> --code <CODE> --no-embed"
    )


def _publish(work: Path, out_file: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(str(out_file) + suffix).unlink(missing_ok=True)
    shutil.move(str(work), str(out_file))
    for suffix in ("-wal", "-shm"):
        Path(str(work) + suffix).unlink(missing_ok=True)


CODE_BY_FOLDER = {"大学物理": "PHY", "计组": "CO", "数据结构": "DS", "概率论": "PROB", "人智导论": "AI"}


def build_all(
    *,
    course_root: Path,
    out_dir: Path,
    embed: Callable[[list[str]], list[list[float]]] | None,
    learner_db: Path | None = None,
) -> list[dict]:
    results = []
    for folder, code in CODE_BY_FOLDER.items():
        path = course_root / folder
        if not path.exists():
            results.append({"code": code, "folder": folder, "skipped": True, "reason": "没有资料文件夹"})
            continue
        try:
            result = build_course_db(
                course_dir=path, code=code, name=folder, out_dir=out_dir, embed=embed, learner_db=learner_db
            )
            results.append({"code": code, "folder": folder, **result})
        except Exception as e:
            results.append({"code": code, "folder": folder, "error": str(e)})
    return results


def iter_notes(notes: Iterable[str]) -> None:
    for n in notes:
        print(f"  {n}")
