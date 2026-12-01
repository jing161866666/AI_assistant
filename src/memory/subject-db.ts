import { existsSync, mkdirSync, readdirSync, rmSync } from "node:fs";
import { basename, dirname, join, resolve } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { paths } from "../db/index.js";

/**
 * 每科独立的学习记忆库（习惯 + 章节进度 + 知识点进度）。
 *
 * 为什么分库：两门课的"第 5 章"完全不是一回事，习惯也常常只对一科成立。
 * 一个库文件写坏了/要备份/要导出单科，都不该牵连其他科目。
 *
 * 边界（故意不搬走的）：
 *  - `event` 仍是全局唯一事实来源，留在 learner.db；习惯重算按 payload.course 过滤。
 *  - 错题、资源、目标、日程等仍共用 learner.db（本次需求只要求习惯与进度分库）。
 *  - `subject.learner_file` 记录该科目用哪个文件；NULL = 还没建（首次读写时建）。
 *
 * 文件命名带 learner 库前缀：`data/learners/learner-phy2.db`。
 * 测试库 `data/test-xxx.db` 会得到 `data/learners/test-xxx-phy2.db`，
 * 这样多个测试套件互不串库，清库也只需删自己前缀的文件。
 */

export interface SubjectDbInfo {
  code: string;
  file: string;
}

const cache = new Map<string, DatabaseSync>();

const SCHEMA = `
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
CREATE UNIQUE INDEX IF NOT EXISTS uq_habit
  ON habit(dimension, key, COALESCE(course_code, ''), COALESCE(context, ''));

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

CREATE TABLE IF NOT EXISTS progress (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  course_code   TEXT NOT NULL,
  kp_code       TEXT NOT NULL,
  kp_name       TEXT,
  chapter_title TEXT,
  status        TEXT NOT NULL DEFAULT 'untouched',
  mastery       REAL NOT NULL DEFAULT 0,
  attempts      INTEGER NOT NULL DEFAULT 0,
  correct       INTEGER NOT NULL DEFAULT 0,
  last_touched_at TEXT,
  UNIQUE(course_code, kp_code)
);
CREATE INDEX IF NOT EXISTS idx_progress_course ON progress(course_code);

CREATE TABLE IF NOT EXISTS subject_meta (
  key   TEXT PRIMARY KEY,
  value TEXT
);
`;

/** data 目录下的 learners 子目录（与 learner.db 同级的 data 目录） */
export function subjectDbDir(): string {
  return resolve(dirname(paths.learnerDb), "learners");
}

/** 默认科目库文件路径；不存在返回 null（调试/测试用） */
export function findSubjectDbFile(code: string): string | null {
  const p = resolve(subjectDbDir(), subjectFileFor(code));
  return existsSync(p) ? p : null;
}

/** 当前 learner 库的前缀：learner / test-subjects-1234 … */
export function learnerBaseName(): string {
  return basename(paths.learnerDb).replace(/\.db$/i, "");
}

export function subjectFileFor(code: string): string {
  return `${learnerBaseName()}-${code.trim().toLowerCase()}.db`;
}

function tune(db: DatabaseSync): void {
  db.exec("PRAGMA journal_mode = WAL");
  db.exec("PRAGMA synchronous = NORMAL");
  db.exec("PRAGMA foreign_keys = ON");
  db.exec("PRAGMA busy_timeout = 5000");
}

/** 打开（必要时创建）某个科目库文件；file 只允许是纯文件名，防路径穿越 */
export function openSubjectFile(file: string): DatabaseSync {
  const safe = basename(file);
  if (safe !== file) throw new Error(`科目库文件名不合法：${file}`);
  const hit = cache.get(safe);
  if (hit) return hit;
  const dir = subjectDbDir();
  mkdirSync(dir, { recursive: true });
  const db = new DatabaseSync(resolve(dir, safe));
  tune(db);
  db.exec(SCHEMA);
  cache.set(safe, db);
  return db;
}

/**
 * 给一个科目库领一段「全局唯一」的 habit id：
 * 每个库 100 万个，通识习惯从 1 开始，永远不会撞上科目库的 id。
 */
function ensureHabitIdBase(learner: DatabaseSync, sdb: DatabaseSync): void {
  const got = sdb.prepare("SELECT value FROM subject_meta WHERE key='habit_id_base'").get() as
    | { value: string }
    | undefined;
  if (got) return;

  /**
   * 领号必须能在外层事务里调用（addSubject/setAiSubjects 会开事务），
   * 所以不写 BEGIN/COMMIT，改用单条原子 UPDATE ... RETURNING。
   */
  const size = 1_000_000;
  const take = (): number | null => {
    const row = learner
      .prepare(
        "UPDATE id_alloc SET next = next + ? WHERE scope='habit_id' RETURNING next - ? AS base",
      )
      .get(size, size) as { base: number } | undefined;
    return row ? Number(row.base) : null;
  };
  let base = take();
  if (base == null) {
    learner
      .prepare("INSERT OR IGNORE INTO id_alloc (scope, next) VALUES ('habit_id', ?)")
      .run(1_000_001 + size);
    base = take() ?? 1_000_001;
  }

  sdb
    .prepare("INSERT OR REPLACE INTO subject_meta (key, value) VALUES ('habit_id_base', ?)")
    .run(String(base));
  // sqlite_sequence 是 AUTOINCREMENT 自带的表；下一次插入从 base 开始
  sdb
    .prepare("INSERT OR REPLACE INTO sqlite_sequence (name, seq) VALUES ('habit', ?)")
    .run(base - 1);
}

/**
 * 取某科目的学习库：优先用 subject.learner_file；
 * 没登记过就绑定默认文件名（新科目 = 新库），并在注册表里补上。
 */
export function subjectDbOf(learner: DatabaseSync, code: string): DatabaseSync {
  const normalized = String(code ?? "")
    .trim()
    .toUpperCase();
  if (!normalized) throw new Error("科目代码不能为空：学习记忆必须属于某一科");
  const row = learner
    .prepare("SELECT learner_file FROM subject WHERE course_code = ?")
    .get(normalized) as { learner_file: string | null } | undefined;
  let file = row?.learner_file;
  if (!file) {
    file = subjectFileFor(normalized);
    learner
      .prepare(
        "UPDATE subject SET learner_file = ?, updated_at = datetime('now') WHERE course_code = ?",
      )
      .run(file, normalized);
  }
  const sdb = openSubjectFile(file);
  ensureHabitIdBase(learner, sdb);
  return sdb;
}

/** 「个人共用」习惯（course_code IS NULL）仍留在 learner.db，不复制到每一科 */
export function commonDb(learner: DatabaseSync): DatabaseSync {
  return learner;
}

/** 已登记科目代码（含已停用；停用不等于删库） */
export function subjectCodes(learner: DatabaseSync): string[] {
  return (
    learner.prepare("SELECT course_code FROM subject ORDER BY course_code").all() as Array<{
      course_code: string;
    }>
  ).map((r) => r.course_code.toUpperCase());
}

/**
 * 把共享 learner.db 里某一科的习惯/进度搬进它的独立库。
 *
 * 只在科目库的 subject_meta 没有 migrated_from_shared 标记时执行，
 * 完成后在源库删除这些行（避免同一结论存两份、改一份另一份变成幽灵）。
 * 每科一个事务，失败只影响该科。
 */
export function migrateSubjectMemory(
  learner: DatabaseSync,
  code: string,
): { migrated: boolean; habits: number; chapters: number; progress: number } {
  const normalized = code.trim().toUpperCase();
  const sdb = subjectDbOf(learner, normalized);
  const done = sdb
    .prepare("SELECT value FROM subject_meta WHERE key='migrated_from_shared'")
    .get() as { value: string } | undefined;
  if (done) return { migrated: false, habits: 0, chapters: 0, progress: 0 };

  const habits = learner
    .prepare("SELECT * FROM habit WHERE course_code = ?")
    .all(normalized) as unknown as Array<Record<string, unknown>>;
  const chapters = learner
    .prepare("SELECT * FROM chapter_progress WHERE course_code = ?")
    .all(normalized) as unknown as Array<Record<string, unknown>>;
  const progress = learner
    .prepare("SELECT * FROM progress WHERE course_code = ?")
    .all(normalized) as unknown as Array<Record<string, unknown>>;

  const newIds = new Map<number, number>();
  sdb.exec("BEGIN");
  try {
    for (const h of habits) {
      const r = sdb
        .prepare(
          `INSERT INTO habit
             (dimension, key, value, course_code, context, confidence, evidence_count,
              status, source, first_seen_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)`,
        )
        .run(
          h.dimension as string,
          h.key as string,
          h.value as string,
          h.course_code as string,
          (h.context as string) ?? null,
          Number(h.confidence ?? 0.5),
          Number(h.evidence_count ?? 0),
          (h.status as string) ?? "active",
          (h.source as string) ?? "model",
          (h.first_seen_at as string) ?? new Date().toISOString(),
          (h.updated_at as string) ?? new Date().toISOString(),
        );
      newIds.set(h.id as number, Number(r.lastInsertRowid));
    }
    for (const h of habits) {
      const newId = newIds.get(h.id as number);
      if (newId == null) continue;
      const rows = learner
        .prepare(
          `SELECT source_type, source_id, snippet, weight, created_at
           FROM habit_evidence WHERE habit_id = ?`,
        )
        .all(h.id as number) as unknown as Array<Record<string, unknown>>;
      for (const e of rows) {
        sdb
          .prepare(
            `INSERT INTO habit_evidence (habit_id, source_type, source_id, snippet, weight, created_at)
           VALUES (?,?,?,?,?,?)`,
          )
          .run(
            newId,
            e.source_type as string,
            (e.source_id as number) ?? null,
            (e.snippet as string) ?? null,
            Number(e.weight ?? 1),
            (e.created_at as string) ?? new Date().toISOString(),
          );
      }
    }
    for (const c of chapters) {
      sdb
        .prepare(
          `INSERT OR IGNORE INTO chapter_progress
           (course_code, chapter_no, chapter_title, status, confidence, source, evidence, updated_at)
         VALUES (?,?,?,?,?,?,?,?)`,
        )
        .run(
          normalized,
          c.chapter_no as number,
          (c.chapter_title as string) ?? null,
          (c.status as string) ?? "learning",
          Number(c.confidence ?? 0.6),
          (c.source as string) ?? "manual",
          (c.evidence as string) ?? null,
          (c.updated_at as string) ?? new Date().toISOString(),
        );
    }
    for (const p of progress) {
      sdb
        .prepare(
          `INSERT OR IGNORE INTO progress
           (course_code, kp_code, kp_name, chapter_title, status, mastery, attempts, correct, last_touched_at)
         VALUES (?,?,?,?,?,?,?,?,?)`,
        )
        .run(
          normalized,
          p.kp_code as string,
          (p.kp_name as string) ?? null,
          (p.chapter_title as string) ?? null,
          (p.status as string) ?? "untouched",
          Number(p.mastery ?? 0),
          Number(p.attempts ?? 0),
          Number(p.correct ?? 0),
          (p.last_touched_at as string) ?? null,
        );
    }
    sdb
      .prepare(
        "INSERT OR REPLACE INTO subject_meta (key, value) VALUES ('migrated_from_shared','1')",
      )
      .run();
    sdb.exec("COMMIT");
  } catch (e) {
    sdb.exec("ROLLBACK");
    throw e;
  }

  // 源库清理：先证据后习惯（FK 在 learner 上仍是级联，但显式删更清楚）
  const delEv = learner.prepare("DELETE FROM habit_evidence WHERE habit_id = ?");
  for (const h of habits) delEv.run(h.id as number);
  learner.prepare("DELETE FROM habit WHERE course_code = ?").run(normalized);
  learner.prepare("DELETE FROM chapter_progress WHERE course_code = ?").run(normalized);
  learner.prepare("DELETE FROM progress WHERE course_code = ?").run(normalized);

  return {
    migrated: true,
    habits: habits.length,
    chapters: chapters.length,
    progress: progress.length,
  };
}

/** 启动时把现有科目的共享记忆迁到各自库；幂等 */
export function migrateAllSubjectMemory(learner: DatabaseSync): {
  subjects: number;
  habits: number;
  chapters: number;
} {
  let habits = 0;
  let chapters = 0;
  let subjects = 0;
  for (const code of subjectCodes(learner)) {
    try {
      const r = migrateSubjectMemory(learner, code);
      if (r.migrated) {
        subjects++;
        habits += r.habits;
        chapters += r.chapters;
        console.log(
          `[subject-db] ${code} 迁移完成：习惯 ${r.habits} 条、章节进度 ${r.chapters} 条 → ${subjectFileFor(code)}`,
        );
      }
    } catch (e) {
      console.error(`[subject-db] ${code} 迁移失败：${(e as Error).message}`);
    }
  }
  return { subjects, habits, chapters };
}

/** 当前进程已打开的科目库（findHabitRow 兜底用：未登记但已建库的科目也能按 id 找到） */
export function openSubjectDbs(): DatabaseSync[] {
  return [...cache.values()];
}

/** 关闭所有科目库连接（脚本/测试结束前调用，否则 Windows 上删不掉文件） */
export function closeSubjectDbs(): void {
  for (const db of cache.values()) {
    try {
      db.close();
    } catch {
      /* 已关闭 */
    }
  }
  cache.clear();
}

/** 删除当前 learner 前缀下的所有科目库文件（测试收尾用；不会动别的库） */
export function dropSubjectDbs(): void {
  closeSubjectDbs();
  const dir = subjectDbDir();
  if (!existsSync(dir)) return;
  const prefix = `${learnerBaseName()}-`;
  for (const f of readdirSync(dir)) {
    if (!f.startsWith(prefix)) continue;
    try {
      rmSync(join(dir, f), { force: true });
    } catch {
      /* Windows 上可能仍被占用，留给系统临时清理 */
    }
  }
}
