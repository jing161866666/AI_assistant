"""SQLite 数据层：与 TS 版 `db/schema/learner.sql` 对齐的表结构 + 连接管理。

两个库：
- **learner.db**（本文件 Store 的主连接）：日程、科目、Todo、错题、事件流 event。
- **每科独立记忆库** `data/learners/<learner>-<code>.db`：习惯、章节进度、章节名
  —— 与 AGENTS §7 一致：跨科目不得串库；通识习惯留在 learner.db。

约定：`event` 只追加，是唯一事实来源；习惯等结论表由 repo_habit.rebuild 幂等重算。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable

LEARNER_SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS term (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  name        TEXT NOT NULL,
  start_date  TEXT NOT NULL,
  total_weeks INTEGER NOT NULL DEFAULT 16,
  is_active   INTEGER NOT NULL DEFAULT 1,
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS term_event (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  term_id       INTEGER REFERENCES term(id) ON DELETE CASCADE,
  kind          TEXT NOT NULL,
  start_date    TEXT NOT NULL,
  end_date      TEXT NOT NULL,
  name          TEXT,
  study_allowed INTEGER NOT NULL DEFAULT 1,
  created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_tevt_range ON term_event(start_date, end_date);

CREATE TABLE IF NOT EXISTS teaching_day (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  date       TEXT NOT NULL UNIQUE,
  kind       TEXT NOT NULL,
  week       INTEGER,
  weekday    INTEGER,
  note       TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_tday_kind ON teaching_day(kind);

CREATE TABLE IF NOT EXISTS class_slot (
  period     INTEGER PRIMARY KEY,
  start_time TEXT NOT NULL,
  end_time   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schedule (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  title       TEXT NOT NULL,
  type        TEXT NOT NULL DEFAULT 'course',
  category    TEXT NOT NULL DEFAULT 'academic',
  source      TEXT NOT NULL DEFAULT 'manual',
  course_code TEXT,
  teacher     TEXT,
  weekday     INTEGER,
  date        TEXT,
  start_time  TEXT,
  end_time    TEXT,
  location    TEXT,
  recurring   INTEGER NOT NULL DEFAULT 0,
  week_start  INTEGER NOT NULL DEFAULT 1,
  week_end    INTEGER NOT NULL DEFAULT 16,
  week_parity TEXT NOT NULL DEFAULT 'all',
  flexibility INTEGER NOT NULL DEFAULT 0,
  intent      TEXT,
  energy      TEXT,
  locked      INTEGER NOT NULL DEFAULT 0,
  priority    INTEGER NOT NULL DEFAULT 0,
  raw_text    TEXT,
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_schedule_weekday ON schedule(weekday);
CREATE INDEX IF NOT EXISTS idx_schedule_cat ON schedule(category);

CREATE TABLE IF NOT EXISTS schedule_exception (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  schedule_id INTEGER REFERENCES schedule(id) ON DELETE CASCADE,
  date        TEXT NOT NULL,
  kind        TEXT NOT NULL,
  new_date    TEXT,
  new_start   TEXT,
  new_end     TEXT,
  note        TEXT,
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_exc_date ON schedule_exception(date);

CREATE TABLE IF NOT EXISTS time_preference (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  weekday_from INTEGER NOT NULL DEFAULT 1,
  weekday_to   INTEGER NOT NULL DEFAULT 7,
  start_time   TEXT,
  end_time     TEXT,
  mode         TEXT NOT NULL,
  applies_to   TEXT NOT NULL DEFAULT 'study',
  strength     INTEGER NOT NULL DEFAULT 1,
  reason       TEXT,
  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS capacity_rule (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  period      TEXT NOT NULL,
  metric      TEXT NOT NULL,
  min_value   INTEGER,
  max_value   INTEGER,
  note        TEXT,
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS subject (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  course_code   TEXT NOT NULL UNIQUE,
  course_name   TEXT NOT NULL,
  textbook_file TEXT,
  textbook_ver  TEXT,
  learner_file  TEXT,
  note          TEXT,
  ai_enabled    INTEGER NOT NULL DEFAULT 0,
  selected_at   TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at    TEXT,
  active        INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS course_alias (
  alias       TEXT NOT NULL,
  course_code TEXT NOT NULL,
  source      TEXT NOT NULL DEFAULT 'model',
  status      TEXT NOT NULL DEFAULT 'pending',
  confidence  REAL,
  reason      TEXT,
  created_at  TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at  TEXT,
  PRIMARY KEY (alias, course_code)
);

CREATE TABLE IF NOT EXISTS course_resource (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  course_code  TEXT,
  kind         TEXT NOT NULL,
  title        TEXT NOT NULL,
  url          TEXT,
  local_status TEXT NOT NULL DEFAULT 'unknown',
  progress     REAL,
  note         TEXT,
  source       TEXT NOT NULL DEFAULT 'user',
  created_at   TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at   TEXT,
  UNIQUE(course_code, kind, title)
);

CREATE TABLE IF NOT EXISTS todo (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  course_code   TEXT,
  title         TEXT NOT NULL,
  detail        TEXT,
  due_date      TEXT NOT NULL,
  est_minutes   INTEGER NOT NULL,
  prefer_window TEXT NOT NULL DEFAULT 'any',
  done          INTEGER NOT NULL DEFAULT 0,
  done_at       TEXT,
  source        TEXT NOT NULL DEFAULT 'manual',
  artifact_id   INTEGER,
  created_at    TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_todo_due ON todo(done, due_date);
CREATE INDEX IF NOT EXISTS idx_todo_course ON todo(course_code);

CREATE TABLE IF NOT EXISTS habit (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  dimension      TEXT NOT NULL,
  key            TEXT NOT NULL,
  value          TEXT NOT NULL,
  course_code    TEXT,
  context        TEXT,
  confidence     REAL NOT NULL DEFAULT 0.5,
  evidence_count INTEGER NOT NULL DEFAULT 0,
  status         TEXT NOT NULL DEFAULT 'active',
  source         TEXT NOT NULL DEFAULT 'model',
  first_seen_at  TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_habit_dim ON habit(dimension);

CREATE TABLE IF NOT EXISTS habit_evidence (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  habit_id    INTEGER NOT NULL REFERENCES habit(id) ON DELETE CASCADE,
  source_type TEXT NOT NULL,
  source_id   INTEGER,
  snippet     TEXT,
  weight      REAL NOT NULL DEFAULT 1.0,
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ev_habit ON habit_evidence(habit_id);

CREATE TABLE IF NOT EXISTS chapter_progress (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  course_code   TEXT NOT NULL,
  chapter_no    INTEGER NOT NULL,
  chapter_title TEXT,
  status        TEXT NOT NULL DEFAULT 'learning',
  confidence    REAL NOT NULL DEFAULT 0.6,
  source        TEXT NOT NULL DEFAULT 'manual',
  evidence      TEXT,
  updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE(course_code, chapter_no)
);
CREATE INDEX IF NOT EXISTS idx_chprog_course ON chapter_progress(course_code);

CREATE TABLE IF NOT EXISTS chapter_name (
  course_code TEXT NOT NULL,
  chapter_no  INTEGER NOT NULL,
  title       TEXT NOT NULL,
  source      TEXT NOT NULL DEFAULT 'user',
  updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (course_code, chapter_no)
);

CREATE TABLE IF NOT EXISTS mistake (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  course_code    TEXT,
  title          TEXT,
  kp_codes       TEXT,
  source         TEXT NOT NULL DEFAULT 'text',
  artifact_id    INTEGER,
  raw_text       TEXT,
  code_lang      TEXT,
  my_answer      TEXT,
  correct_answer TEXT,
  error_type     TEXT,
  error_detail   TEXT,
  tags           TEXT,
  difficulty     INTEGER,
  resolved       INTEGER NOT NULL DEFAULT 0,
  saved_at       TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_mistake_course ON mistake(course_code);
CREATE INDEX IF NOT EXISTS idx_mistake_type ON mistake(error_type);

CREATE TABLE IF NOT EXISTS mistake_attempt (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  mistake_id   INTEGER NOT NULL REFERENCES mistake(id) ON DELETE CASCADE,
  attempted_at TEXT NOT NULL DEFAULT (datetime('now')),
  correct      INTEGER NOT NULL,
  my_answer    TEXT,
  note         TEXT
);
CREATE INDEX IF NOT EXISTS idx_attempt_mistake ON mistake_attempt(mistake_id);

CREATE TABLE IF NOT EXISTS event (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  ts       TEXT NOT NULL DEFAULT (datetime('now')),
  type     TEXT NOT NULL,
  ref_type TEXT,
  ref_id   INTEGER,
  payload  TEXT
);
CREATE INDEX IF NOT EXISTS idx_event_ts ON event(ts);
CREATE INDEX IF NOT EXISTS idx_event_type ON event(type);

CREATE TABLE IF NOT EXISTS artifact (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  kind       TEXT NOT NULL,
  filename   TEXT NOT NULL,
  path       TEXT NOT NULL,
  sha256     TEXT NOT NULL,
  bytes      INTEGER,
  parsed     INTEGER NOT NULL DEFAULT 0,
  parse_note TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS conversation (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  title       TEXT,
  course_code TEXT,
  created_at  TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS message (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  conversation_id INTEGER NOT NULL REFERENCES conversation(id) ON DELETE CASCADE,
  role            TEXT NOT NULL,
  content         TEXT NOT NULL,
  model           TEXT,
  tokens_in       INTEGER,
  tokens_out      INTEGER,
  created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_msg_conv ON message(conversation_id);

CREATE TABLE IF NOT EXISTS id_alloc (
  scope TEXT PRIMARY KEY,
  next  INTEGER NOT NULL DEFAULT 1
);
"""

SUBJECT_SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS habit (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  dimension      TEXT NOT NULL,
  key            TEXT NOT NULL,
  value          TEXT NOT NULL,
  course_code    TEXT,
  context        TEXT,
  confidence     REAL NOT NULL DEFAULT 0.5,
  evidence_count INTEGER NOT NULL DEFAULT 0,
  status         TEXT NOT NULL DEFAULT 'active',
  source         TEXT NOT NULL DEFAULT 'model',
  first_seen_at  TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_habit_dim ON habit(dimension);

CREATE TABLE IF NOT EXISTS habit_evidence (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  habit_id    INTEGER NOT NULL REFERENCES habit(id) ON DELETE CASCADE,
  source_type TEXT NOT NULL,
  source_id   INTEGER,
  snippet     TEXT,
  weight      REAL NOT NULL DEFAULT 1.0,
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ev_habit ON habit_evidence(habit_id);

CREATE TABLE IF NOT EXISTS chapter_progress (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  course_code   TEXT NOT NULL,
  chapter_no    INTEGER NOT NULL,
  chapter_title TEXT,
  status        TEXT NOT NULL DEFAULT 'learning',
  confidence    REAL NOT NULL DEFAULT 0.6,
  source        TEXT NOT NULL DEFAULT 'manual',
  evidence      TEXT,
  updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE(course_code, chapter_no)
);

CREATE TABLE IF NOT EXISTS chapter_name (
  course_code TEXT NOT NULL,
  chapter_no  INTEGER NOT NULL,
  title       TEXT NOT NULL,
  source      TEXT NOT NULL DEFAULT 'user',
  updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (course_code, chapter_no)
);

CREATE TABLE IF NOT EXISTS subject_meta (
  key   TEXT PRIMARY KEY,
  value TEXT
);
"""


def _tune(conn: sqlite3.Connection, path: str) -> None:
    if path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")


class Store:
    """一个 learner.db 连接，外加按需打开的科目记忆库。

    - 通识数据（course_code 为空）与日程/科目/Todo/错题都在 learner.db。
    - 科目的习惯与章节进度落在 `learners/<learner>-<code>.db`，与 TS 版同一套约定。
    """

    def __init__(self, path: str | Path, *, subject_dir: str | Path | None = None) -> None:
        self.path = str(path)
        self._subject_dir = (
            Path(subject_dir)
            if subject_dir is not None
            else Path(self.path).parent / "learners"
            if self.path != ":memory:"
            else None
        )
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        _tune(self.conn, self.path)
        self.conn.executescript(LEARNER_SCHEMA)
        self._subject_conns: dict[str, sqlite3.Connection] = {}

    # ── 基础工具 ───────────────────────────────────
    def q(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return list(self.conn.execute(sql, tuple(params)))

    def one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, tuple(params)).fetchone()

    def x(self, sql: str, params: Iterable[Any] = ()) -> int:
        cur = self.conn.execute(sql, tuple(params))
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def event(
        self,
        type_: str,
        *,
        ref_type: str | None = None,
        ref_id: int | None = None,
        payload: dict[str, Any] | None = None,
    ) -> int:
        return self.x(
            "INSERT INTO event (type, ref_type, ref_id, payload) VALUES (?,?,?,?)",
            (type_, ref_type, ref_id, json.dumps(payload, ensure_ascii=False) if payload is not None else None),
        )

    # ── 科目记忆库 ─────────────────────────────────
    def learner_stem(self) -> str:
        return Path(self.path).stem

    def subject_file(self, code: str) -> str:
        return f"{self.learner_stem()}-{code.strip().lower()}.db"

    def subject_db(self, code: str) -> sqlite3.Connection:
        key = code.strip().upper()
        if key in self._subject_conns:
            return self._subject_conns[key]
        if self._subject_dir is None:
            raise RuntimeError("内存库没有科目库目录：请给 Store 传 subject_dir")
        self._subject_dir.mkdir(parents=True, exist_ok=True)
        file = self.subject_file(key)
        conn = sqlite3.connect(str(self._subject_dir / file), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        _tune(conn, str(self._subject_dir / file))
        conn.executescript(SUBJECT_SCHEMA)
        self._subject_conns[key] = conn
        # 登记到 subject 表，和 TS 版一致：learner_file 指向实际文件名
        row = self.one("SELECT learner_file FROM subject WHERE course_code = ?", (key,))
        if row is not None and not row["learner_file"]:
            self.x("UPDATE subject SET learner_file = ? WHERE course_code = ?", (file, key))
        return conn

    def habit_db(self, course: str | None) -> sqlite3.Connection:
        code = (course or "").strip().upper()
        return self.subject_db(code) if code else self.conn

    def progress_db(self, course: str) -> sqlite3.Connection:
        return self.subject_db(course)

    def close(self) -> None:
        for conn in self._subject_conns.values():
            conn.close()
        self._subject_conns.clear()
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def open_store(path: str | Path = ":memory:", *, subject_dir: str | Path | None = None) -> Store:
    return Store(path, subject_dir=subject_dir)
