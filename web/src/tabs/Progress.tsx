import { useCallback, useEffect, useState } from "react";

interface Chapter {
  chapter_no: number;
  /** 合并用户改名后的显示名 */
  chapter_title: string;
  /** 教材库原名，用于「恢复原名」 */
  library_title?: string;
  /** 是否被用户改过名 */
  edited?: boolean;
  status: string;
}

interface ProgressData {
  courseCode?: string;
  maxChapterNo: number | null;
  learned: number[];
  /** 已学上限之内被跳过的章节（断层），必须提示，否则模型会当学过 */
  gaps?: number[];
  guard?: "ok" | "no-progress";
  chapters: Chapter[];
  preferences: Array<{
    id?: number;
    weekday_from: number;
    weekday_to: number;
    start_time: string | null;
    end_time: string | null;
    mode: string;
    reason: string | null;
  }>;
  capacities: Array<{
    period: string;
    metric: string;
    min_value: number | null;
    max_value: number | null;
  }>;
  goals: Array<{ title: string; deadline: string | null }>;
}

const WD = ["一", "二", "三", "四", "五", "六", "日"];

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...init });
  const j = (await res.json()) as T & { error?: string };
  if (!res.ok) throw new Error(j.error ?? `${res.status}`);
  return j;
}

/**
 * 当前科目的「具体展示」：章节网格 + 时段偏好。
 * 科目卡片由父级「科目与进度」页渲染，这里不再重复一份。
 */
export default function Progress({ course, onChanged }: { course: string; onChanged: () => void }) {
  const [data, setData] = useState<ProgressData | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  /** 教材库里真实存在的章节（含改名后的名称）；不存在的不显示 */
  const [chapters, setChapters] = useState<Chapter[]>([]);
  /** 重命名模式：开启后点章节不会推进进度，而是打开改名框 */
  const [renameMode, setRenameMode] = useState(false);
  const [editingNo, setEditingNo] = useState<number | null>(null);
  const [editTitle, setEditTitle] = useState("");
  const [editLibraryTitle, setEditLibraryTitle] = useState("");
  /** 新增「不想学」时段的表单：默认就是最常见的午休 12:00-13:30 */
  const [pref, setPref] = useState({
    weekdayFrom: 1,
    weekdayTo: 7,
    start: "12:00",
    end: "13:30",
    mode: "avoid" as "avoid" | "prefer",
    reason: "午休",
  });
  const q = `?course=${encodeURIComponent(course)}`;

  const load = useCallback(async () => {
    try {
      const d = await req<ProgressData>(`/api/progress${q}`);
      setData(d);
      // 章节以教材库为准：没有的章不显示，名称取用户改名后的
      const ch = await req<{ chapters: Chapter[] }>(`/api/progress/chapters${q}`);
      setChapters(Array.isArray(ch.chapters) ? ch.chapters : []);
    } catch (e) {
      setErr((e as Error).message);
    }
  }, [q]);

  useEffect(() => {
    void load();
  }, [load]);

  /** 新增一条「不想学 / 适合学」时段；排期时它会同时进提示词和代码校验 */
  const addPref = async (): Promise<void> => {
    setBusy(true);
    setErr(null);
    try {
      await req("/api/preferences", { method: "POST", body: JSON.stringify(pref) });
      await load();
      onChanged();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const removePref = async (id: number): Promise<void> => {
    try {
      await req(`/api/preferences/${id}`, { method: "DELETE" });
      await load();
      onChanged();
    } catch (e) {
      setErr((e as Error).message);
    }
  };

  const advance = async (n: number): Promise<void> => {
    setBusy(true);
    setErr(null);
    try {
      const d = await req<ProgressData>("/api/progress/advance", {
        method: "POST",
        body: JSON.stringify({ chapterNo: n, course }),
      });
      setData(d);
      await load();
      onChanged();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const reset = async (): Promise<void> => {
    setBusy(true);
    setErr(null);
    try {
      // 一次删掉该科目的全部章节进度；不要逐章写 not_started（会凭空留下 1..40 个空章）
      await req(`/api/progress${q}`, { method: "DELETE" });
      await load();
      onChanged();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  /** 进入改名：把当前名称与教材原名都带上，便于「恢复原名」 */
  const startRename = (c: Chapter): void => {
    setEditingNo(c.chapter_no);
    setEditTitle(c.chapter_title);
    setEditLibraryTitle(c.library_title ?? "");
    setErr(null);
  };

  const saveRename = async (): Promise<void> => {
    if (editingNo == null) return;
    setBusy(true);
    setErr(null);
    try {
      const r = await req<{ chapters: Chapter[] }>(`/api/progress/chapters/${editingNo}`, {
        method: "PUT",
        body: JSON.stringify({ course, title: editTitle }),
      });
      if (Array.isArray(r.chapters)) setChapters(r.chapters);
      setEditingNo(null);
      // 画像原文里也有章节表，改名后重新拉一次
      await load();
      onChanged();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const restoreName = async (): Promise<void> => {
    if (editingNo == null) return;
    setEditTitle("");
    setBusy(true);
    setErr(null);
    try {
      const r = await req<{ chapters: Chapter[] }>(`/api/progress/chapters/${editingNo}`, {
        method: "PUT",
        body: JSON.stringify({ course, title: "" }),
      });
      if (Array.isArray(r.chapters)) setChapters(r.chapters);
      setEditingNo(null);
      await load();
      onChanged();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  if (!data) return <div className="center">{err ?? "加载中…"}</div>;

  return (
    <div className="page">
      <section className="panel">
        <div className="row between">
          <h2>具体展示</h2>
          <span className="row">
            <span className="meta">
              {data.maxChapterNo != null ? `已学到第 ${data.maxChapterNo} 章` : "尚未设置"}
            </span>
            <button
              type="button"
              className={renameMode ? "on" : ""}
              onClick={() => {
                setRenameMode((v) => !v);
                setEditingNo(null);
              }}
            >
              {renameMode ? "退出改名" : "重命名章节"}
            </button>
          </span>
        </div>

        {data.gaps && data.gaps.length > 0 && (
          <div className="alert">
            ⚠ 中间有跳过：第 {data.gaps.join("、")} 章没确认学过。模型会把它们当<b>没学</b>——
            检索时这些章节的正文不会进上下文，讲授也不会默认你会。
          </div>
        )}

        <div className="chapgrid">
          {chapters.map((c) => {
            const n = c.chapter_no;
            const s = c.status;
            const isCurrent = data.maxChapterNo === n;
            return (
              <button
                type="button"
                key={n}
                className={`chap st-${s}${isCurrent ? " cur" : ""}`}
                onClick={() => (renameMode ? startRename(c) : void advance(n))}
                disabled={busy}
                title={
                  renameMode
                    ? `改第 ${n} 章的名称`
                    : isCurrent
                      ? "当前正在学"
                      : `设进度为第 ${n} 章`
                }
              >
                <b>{n}</b>
                <i className="chapname" title={c.chapter_title}>
                  {c.chapter_title}
                  {c.edited ? "（自定义）" : ""}
                </i>
                <span>
                  {renameMode
                    ? "改名"
                    : s === "done"
                      ? "已学完"
                      : s === "learning"
                        ? "在学"
                        : "未学"}
                </span>
              </button>
            );
          })}
        </div>

        {editingNo != null && (
          <div className="row wrap renamebox">
            <b>第 {editingNo} 章</b>
            <input
              type="text"
              value={editTitle}
              maxLength={60}
              placeholder={editLibraryTitle || "如：静电场"}
              style={{ width: 260 }}
              onChange={(e) => setEditTitle(e.target.value)}
            />
            <button
              type="button"
              className="primary"
              disabled={busy || !editTitle.trim()}
              onClick={() => void saveRename()}
            >
              保存
            </button>
            <button type="button" disabled={busy} onClick={() => setEditingNo(null)}>
              取消
            </button>
            {editLibraryTitle && (
              <button type="button" disabled={busy} onClick={() => void restoreName()}>
                恢复原名（{editLibraryTitle}）
              </button>
            )}
          </div>
        )}

        <div className="row">
          <button type="button" className="danger" onClick={() => void reset()} disabled={busy}>
            清空进度
          </button>
          {busy && <span className="meta">写入中…</span>}
        </div>
        {err && <div className="alert errbox">{err}</div>}
      </section>

      <section className="panel" hidden>
        <h2>时段偏好（这个点我不想学）</h2>

        <div className="row wrap">
          <label className="inline">
            <span>从</span>
            <select
              value={pref.weekdayFrom}
              onChange={(e) => setPref({ ...pref, weekdayFrom: Number(e.target.value) })}
            >
              {WD.map((d, i) => (
                <option key={d} value={i + 1}>
                  周{d}
                </option>
              ))}
            </select>
          </label>
          <label className="inline">
            <span>到</span>
            <select
              value={pref.weekdayTo}
              onChange={(e) => setPref({ ...pref, weekdayTo: Number(e.target.value) })}
            >
              {WD.map((d, i) => (
                <option key={d} value={i + 1}>
                  周{d}
                </option>
              ))}
            </select>
          </label>
          <label className="inline">
            <span>时间</span>
            <input
              type="time"
              value={pref.start}
              onChange={(e) => setPref({ ...pref, start: e.target.value })}
            />
            <span>–</span>
            <input
              type="time"
              value={pref.end}
              onChange={(e) => setPref({ ...pref, end: e.target.value })}
            />
          </label>
          <select
            value={pref.mode}
            onChange={(e) => setPref({ ...pref, mode: e.target.value as "avoid" | "prefer" })}
          >
            <option value="avoid">不想学</option>
            <option value="prefer">适合学</option>
          </select>
          <input
            type="text"
            placeholder="原因（如 午休）"
            value={pref.reason}
            onChange={(e) => setPref({ ...pref, reason: e.target.value })}
          />
          <button type="button" className="primary" onClick={() => void addPref()} disabled={busy}>
            添加
          </button>
        </div>

        {(data.preferences ?? []).length > 0 && (
          <ul className="list">
            {(data.preferences ?? []).map((p) => (
              <li key={p.id ?? `${p.weekday_from}-${p.start_time}-${p.mode}`}>
                <span className={p.mode === "avoid" ? "dot cat-work" : "dot cat-life"} />
                <span className="name">
                  周{WD[p.weekday_from - 1]}
                  {p.weekday_to !== p.weekday_from ? `~周${WD[p.weekday_to - 1]}` : ""}{" "}
                  {p.start_time ? `${p.start_time}-${p.end_time ?? "24:00"}` : "全天"}
                </span>
                <span className="meta">
                  {p.mode === "avoid" ? "不想学" : "适合学"}
                  {p.reason ? ` · ${p.reason}` : ""}
                </span>
                {p.id != null && (
                  <button type="button" className="link" onClick={() => void removePref(p.id!)}>
                    删除
                  </button>
                )}
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
