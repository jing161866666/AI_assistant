import "dotenv/config";
import assert from "node:assert/strict";
import { existsSync, rmSync } from "node:fs";
import { resolve } from "node:path";

/**
 * 每科独立学习库自测（不调模型）。
 *
 * 覆盖：
 *   1) 两个科目的习惯/章节进度落在不同文件，互不可见
 *   2) 通识习惯仍留在 learner.db，所有科目共享
 *   3) 注册表 learner_file 指向各自的库
 *   4) 老库迁移：共享行搬到科目库、源行删除、幂等
 *   5) habit id 全局唯一（避免按 id 删除时删错科目）
 */

const DB_FILE = resolve(`data/test-subject-db-${process.pid}.db`);
for (const s of ["", "-wal", "-shm"]) rmSync(DB_FILE + s, { force: true });
process.env.DB_PATH = DB_FILE;

const { getLearnerDb } = await import("../src/db/index.js");
const { saveManualHabit, listManualHabits } = await import("../src/memory/habit-manual.js");
const { advanceTo, listChapterProgress } = await import("../src/memory/chapter-progress.js");
const { dropSubjectDbs, findSubjectDbFile, migrateSubjectMemory, subjectDbOf, subjectFileFor } =
  await import("../src/memory/subject-db.js");
const { findHabitRow } = await import("../src/memory/habit-store.js");
const { addSubject, getSubject } = await import("../src/memory/subjects.js");

const db = getLearnerDb();

let pass = 0;
let fail = 0;
function check(name: string, fn: () => void): void {
  try {
    fn();
    pass++;
    console.log(`  ✓ ${name}`);
  } catch (e) {
    fail++;
    console.log(`  ✗ ${name}`);
    console.log(`      ${(e as Error).message.split("\n")[0]}`);
  }
}

console.log("\n【1】两科各建各的库");
addSubject(db, { code: "PHY2", name: "大学物理(B)II" });
addSubject(db, { code: "DS", name: "数据结构" });
const phy = subjectDbOf(db, "PHY2");
const ds = subjectDbOf(db, "DS");

check("注册表 learner_file 指向各自的库文件", () => {
  assert.equal(getSubject(db, "PHY2")!.learner_file, subjectFileFor("PHY2"));
  assert.equal(getSubject(db, "DS")!.learner_file, subjectFileFor("DS"));
  assert.notEqual(subjectFileFor("PHY2"), subjectFileFor("DS"));
  assert.ok(existsSync(findSubjectDbFile("PHY2")!));
  assert.ok(existsSync(findSubjectDbFile("DS")!));
});

check("科目习惯只落自己的库", () => {
  saveManualHabit(db, {
    dimension: "learn_method",
    key: "物理",
    value: "看网课",
    course_code: "PHY2",
  });
  saveManualHabit(db, {
    dimension: "learn_method",
    key: "数据结构",
    value: "刷题",
    course_code: "DS",
  });
  const phyRows = phy.prepare("SELECT key FROM habit").all() as Array<{ key: string }>;
  const dsRows = ds.prepare("SELECT key FROM habit").all() as Array<{ key: string }>;
  assert.deepEqual(
    phyRows.map((r) => r.key),
    ["物理"],
  );
  assert.deepEqual(
    dsRows.map((r) => r.key),
    ["数据结构"],
  );
});

check("通识习惯留在 learner.db，两科都能看到", () => {
  saveManualHabit(db, { dimension: "attention", key: "专注", value: "40 分钟" });
  const common = db.prepare("SELECT key FROM habit WHERE course_code IS NULL").all() as Array<{
    key: string;
  }>;
  assert.deepEqual(
    common.map((r) => r.key),
    ["专注"],
  );
  assert.ok(listManualHabits(db, "PHY2").some((h) => h.key === "专注"));
  assert.ok(listManualHabits(db, "DS").some((h) => h.key === "专注"));
});

check("章节进度也按库隔离", () => {
  advanceTo(db, "PHY2", 3);
  advanceTo(db, "DS", 1);
  assert.equal(listChapterProgress(db, "PHY2").length, 3);
  assert.equal(listChapterProgress(db, "DS").length, 1);
  const phyCount = Number(
    (phy.prepare("SELECT COUNT(*) c FROM chapter_progress").get() as { c: number }).c,
  );
  const dsCount = Number(
    (ds.prepare("SELECT COUNT(*) c FROM chapter_progress").get() as { c: number }).c,
  );
  assert.equal(phyCount, 3);
  assert.equal(dsCount, 1);
});

console.log("\n【2】按 id 找习惯不会跨库误删");
check("科目习惯 id 与通识 id 不冲突", () => {
  const common = db.prepare("SELECT id FROM habit WHERE course_code IS NULL").get() as {
    id: number;
  };
  const phyHabit = phy.prepare("SELECT id FROM habit").get() as { id: number };
  assert.ok(phyHabit.id >= 1_000_000, `科目库 id 应从 1000001 开始，实际 ${phyHabit.id}`);
  assert.ok(common.id < 1_000_000);
  assert.equal(findHabitRow(db, common.id)!.db, db);
  assert.equal(findHabitRow(db, phyHabit.id)!.db, phy);
});

console.log("\n【3】老库迁移：共享行搬到科目库");
check("迁移后源行删除、目标行存在、科目库已绑定", () => {
  // 直接登记一个"还没分库"的老科目，并把旧版数据写进共享库
  db.prepare("INSERT INTO subject (course_code, course_name) VALUES ('OLD','旧科目')").run();
  db.prepare(
    `INSERT INTO habit (dimension,key,value,course_code,confidence,evidence_count)
     VALUES ('error_pattern','错误:单位','careless','OLD',0.7,2)`,
  ).run();
  db.prepare(
    "INSERT INTO chapter_progress (course_code, chapter_no, status) VALUES ('OLD',2,'learning')",
  ).run();

  const r = migrateSubjectMemory(db, "OLD");
  assert.equal(r.migrated, true);
  assert.equal(r.habits, 1);
  assert.equal(r.chapters, 1);
  const oldDb = subjectDbOf(db, "OLD");
  assert.equal((oldDb.prepare("SELECT COUNT(*) c FROM habit").get() as { c: number }).c, 1);
  assert.equal(
    (oldDb.prepare("SELECT COUNT(*) c FROM chapter_progress").get() as { c: number }).c,
    1,
  );
  // 源库不再保留该科目的行，避免"两份结论互相打架"
  assert.equal(
    (db.prepare("SELECT COUNT(*) c FROM habit WHERE course_code='OLD'").get() as { c: number }).c,
    0,
  );
  assert.equal(
    (
      db.prepare("SELECT COUNT(*) c FROM chapter_progress WHERE course_code='OLD'").get() as {
        c: number;
      }
    ).c,
    0,
  );
  assert.equal(getSubject(db, "OLD")!.learner_file, subjectFileFor("OLD"));
});

check("迁移幂等：第二次不会重复搬", () => {
  const again = migrateSubjectMemory(db, "OLD");
  assert.equal(again.migrated, false);
  assert.equal(
    (subjectDbOf(db, "OLD").prepare("SELECT COUNT(*) c FROM habit").get() as { c: number }).c,
    1,
  );
});

db.close();
dropSubjectDbs();
for (const s of ["", "-wal", "-shm"]) rmSync(DB_FILE + s, { force: true });

console.log(`\n通过 ${pass} / 失败 ${fail}`);
if (fail > 0) process.exit(1);
