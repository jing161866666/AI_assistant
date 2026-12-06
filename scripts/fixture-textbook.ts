import { copyFileSync, existsSync, mkdirSync, readFileSync } from "node:fs";
import { dirname } from "node:path";
import { DatabaseSync } from "node:sqlite";

/**
 * 教材库测试夹具：有用户真实库就复制，没有（CI 空仓/新机器）就造一个最小库。
 *
 * 为什么需要：`data/textbook/*.db` 是用户语料构建产物，不进仓库。
 * 测试要验证"教材库连接缓存 / 科目同步"，不该因为缺语料就整条 CI 变红。
 */
export function ensureTextbookFixture(src: string, dst: string): "copy" | "fixture" {
  mkdirSync(dirname(dst), { recursive: true });
  if (existsSync(src)) {
    copyFileSync(src, dst);
    return "copy";
  }

  const db = new DatabaseSync(dst);
  try {
    db.exec(readFileSync("db/schema/textbook.sql", "utf8"));
    db.prepare("INSERT INTO course (code, name, school, term, description) VALUES (?,?,?,?,?)").run(
      "PHY",
      "大学物理(B)II",
      "东南大学",
      "",
      "测试夹具",
    );
    db.prepare("INSERT INTO textbook (course_code, title) VALUES (?,?)").run(
      "PHY",
      "大学物理（测试夹具）",
    );
    const chapters: Array<[number, string]> = [
      [1, "质点运动学"],
      [2, "牛顿定律"],
      [3, "动量守恒"],
    ];
    for (const [no, title] of chapters) {
      db.prepare(
        "INSERT INTO chapter (textbook_id, level, seq, title, chapter_no) VALUES (1,1,?,?,?)",
      ).run(no, title, no);
      db.prepare(
        "INSERT INTO chunk (textbook_id, chapter_id, seq, text, n_chars) VALUES (1,?,1,?,?)",
      ).run(no, `${title} 测试片段`, title.length + 5);
    }
    db.exec("INSERT INTO chunk_fts (rowid, text) SELECT id, text FROM chunk");
    db.prepare("INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)").run("version", "fixture");
    return "fixture";
  } finally {
    db.close();
  }
}
