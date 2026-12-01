import type { DatabaseSync } from "node:sqlite";
import {
  openSubjectDbs,
  subjectCodes,
  subjectDbDir,
  subjectDbOf,
  subjectFileFor,
} from "./subject-db.js";

/**
 * 跨「个人共用库（learner.db）+ 各科目库」读取习惯的只读助手。
 *
 * 写入永远只有一个落点：
 *  - course_code 非空 → 该科目的独立库（subjectDbOf）
 *  - course_code 为空 → learner.db（通识习惯，所有科目共享）
 *
 * 读的时候必须两边都看：画像要看到"通识 + 本科目"，
 * 排期要看到"通识 + 参与排期的科目"。只读一边就会让用户觉得
 * "我明明填了，怎么模型没看见"。
 */

export interface HabitRow {
  id: number;
  dimension: string;
  key: string;
  value: string;
  course_code: string | null;
  context: string | null;
  confidence: number;
  evidence_count: number;
  status: string;
  source: string;
  first_seen_at: string;
  updated_at: string;
}

export interface HabitWithDb extends HabitRow {
  db: DatabaseSync;
}

export function habitDbFor(learner: DatabaseSync, course: string | null | undefined): DatabaseSync {
  const code = course?.trim().toUpperCase() || null;
  return code ? subjectDbOf(learner, code) : learner;
}

/** 指定科目集合的库；不传 = 全部已登记科目 */
export function subjectHabitDbs(
  learner: DatabaseSync,
  codes?: string[] | null,
): Array<{ code: string; db: DatabaseSync }> {
  const wanted = codes?.length
    ? [...new Set(codes.map((c) => c.trim().toUpperCase()).filter(Boolean))]
    : subjectCodes(learner);
  return wanted.map((code) => ({ code, db: subjectDbOf(learner, code) }));
}

export interface ReadHabitOptions {
  /** 只读这些科目；null/不传 = 全部已登记科目 */
  codes?: string[] | null;
  /** 是否带上个人共用（course_code IS NULL） */
  includeCommon?: boolean;
  /** 只要某个维度集合 */
  dimensions?: string[];
  /** 只要 active */
  activeOnly?: boolean;
  /** 只要用户自述 */
  manualOnly?: boolean;
}

export function readHabitRows(learner: DatabaseSync, opts: ReadHabitOptions = {}): HabitWithDb[] {
  const where: string[] = [];
  const args: string[] = [];
  if (opts.activeOnly) where.push("status = 'active'");
  if (opts.manualOnly) where.push("source = 'manual'");
  if (opts.dimensions?.length) {
    where.push(`dimension IN (${opts.dimensions.map(() => "?").join(",")})`);
    args.push(...opts.dimensions);
  }
  const base = where.length ? ` WHERE ${where.join(" AND ")}` : "";
  const order = " ORDER BY dimension, confidence DESC";

  const out: HabitWithDb[] = [];
  if (opts.includeCommon !== false) {
    // 通识库只取 course_code IS NULL：旧版遗留在 learner.db 的科目行不再当作通识读，
    // 否则同一门课会出现"科目库 + 旧共享库"两份，画像里重复且互相覆盖。
    const commonWhere = where.length
      ? ` WHERE course_code IS NULL AND ${where.join(" AND ")}`
      : " WHERE course_code IS NULL";
    const rows = learner
      .prepare(`SELECT * FROM habit${commonWhere}${order}`)
      .all(...args) as unknown as HabitRow[];
    for (const r of rows) out.push({ ...r, db: learner });
  }
  for (const { db } of subjectHabitDbs(learner, opts.codes)) {
    const rows = db
      .prepare(`SELECT * FROM habit${base}${order}`)
      .all(...args) as unknown as HabitRow[];
    for (const r of rows) out.push({ ...r, db });
  }
  return out;
}

/** 按 id 找到习惯落在哪个库（id 只在单库内唯一，所以必须带科目/逐个库找） */
export function findHabitRow(
  learner: DatabaseSync,
  id: number,
): { db: DatabaseSync; row: HabitRow } | null {
  const common = learner.prepare("SELECT * FROM habit WHERE id = ?").get(id) as
    | HabitRow
    | undefined;
  if (common) return { db: learner, row: common };
  const tried = new Set<DatabaseSync>();
  for (const { db } of subjectHabitDbs(learner)) {
    tried.add(db);
    const row = db.prepare("SELECT * FROM habit WHERE id = ?").get(id) as HabitRow | undefined;
    if (row) return { db, row };
  }
  // 未登记但已建库的科目（测试/迁移中间态）也要能找到
  for (const db of openSubjectDbs()) {
    if (tried.has(db)) continue;
    const row = db.prepare("SELECT * FROM habit WHERE id = ?").get(id) as HabitRow | undefined;
    if (row) return { db, row };
  }
  return null;
}

/** 科目页卡片上的"习惯数"：每个库只数自己的 active 行 */
export function activeHabitCounts(learner: DatabaseSync): Map<string, number> {
  const out = new Map<string, number>();
  for (const code of subjectCodes(learner)) {
    const db = subjectDbOf(learner, code);
    const n = Number(
      (
        db
          .prepare("SELECT COUNT(*) AS c FROM habit WHERE status = 'active' AND course_code = ?")
          .get(code) as { c: number }
      ).c,
    );
    out.set(code, n);
  }
  return out;
}

export interface ChapterRow {
  id: number;
  course_code: string;
  chapter_no: number;
  chapter_title: string | null;
  status: string;
  confidence: number;
  source: string;
  evidence: string | null;
  updated_at: string;
}

/** 全科目的章节进度（科目页概览用；按库读，不合并成一条） */
export function allChapterRows(learner: DatabaseSync): ChapterRow[] {
  const out: ChapterRow[] = [];
  for (const code of subjectCodes(learner)) {
    const db = subjectDbOf(learner, code);
    const rows = db
      .prepare("SELECT * FROM chapter_progress WHERE course_code = ?")
      .all(code) as unknown as ChapterRow[];
    out.push(...rows);
  }
  return out;
}

/** 科目库文件是否已经落盘（界面展示"记忆库已建立"时用） */
export function subjectDbFileInfo(code: string): { file: string; dir: string } {
  return { file: subjectFileFor(code), dir: subjectDbDir() };
}
