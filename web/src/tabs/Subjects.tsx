import { useState } from "react";
import { api } from "../api.ts";
import AiSubjectsPanel from "../components/AiSubjectsPanel.tsx";
import HabitInputPanel from "../components/HabitInputPanel.tsx";
import type { SubjectSummary } from "../types.ts";
import Progress from "./Progress.tsx";

/**
 * 「科目」页 —— 增加科目的框架。
 *
 * 科目管理、AI 辅助授权、当前科目进度与学习习惯合并在此页，避免重复入口。
 */
export default function Subjects({
  subjects,
  currentCourse,
  onPickCourse,
  onChanged,
  onOpenSetup,
}: {
  subjects: SubjectSummary[];
  currentCourse: string;
  onPickCourse: (code: string) => void;
  onChanged: () => void;
  /** 打开课表导入向导（首次设置就是它） */
  onOpenSetup?: () => void;
}) {
  const [code, setCode] = useState("");
  const [name, setName] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  /** 正在改名的科目代码；null = 没有在改 */
  const [editingCode, setEditingCode] = useState<string | null>(null);
  const [editName, setEditName] = useState("");
  const [editNote, setEditNote] = useState("");

  const submit = async (): Promise<void> => {
    setBusy(true);
    setErr(null);
    setMsg(null);
    try {
      const r = await api.addSubject({
        code: code.trim(),
        name: name.trim() || undefined,
        note: note.trim() || undefined,
      });
      setMsg(r.message);
      setCode("");
      setName("");
      setNote("");
      onChanged();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const archive = async (c: string): Promise<void> => {
    setBusy(true);
    setErr(null);
    setMsg(null);
    try {
      const r = await api.archiveSubject(c);
      setMsg(r.message);
      onChanged();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  /** 科目名称/备注可改，科目代码是所有记忆的锚点，不在这里改 */
  const startEditSubject = (s: SubjectSummary): void => {
    setEditingCode(s.code);
    setEditName(s.name);
    setEditNote(s.note ?? "");
    setErr(null);
    setMsg(null);
  };

  const saveSubject = async (code: string): Promise<void> => {
    setBusy(true);
    setErr(null);
    setMsg(null);
    try {
      const r = await api.updateSubject(code, {
        name: editName.trim(),
        note: editNote.trim() || null,
      });
      setMsg(`已更新「${r.subject.name}」（${r.subject.code}）`);
      setEditingCode(null);
      onChanged();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="page">
      <AiSubjectsPanel onChanged={onChanged} />

      <section className="panel">
        <div className="row between">
          <h2>我的进度</h2>
          <span className="row">
            {onOpenSetup && (
              <button type="button" onClick={onOpenSetup}>
                导入 / 重新导入课表
              </button>
            )}
          </span>
        </div>

        <details className="addsubject">
          <summary className="meta">添加科目 / 管理科目</summary>
          <div className="formrow" style={{ marginTop: 8 }}>
            <label className="inline">
              <span>科目代码</span>
              <input
                value={code}
                placeholder="如 DS / MATH2 / CS101"
                maxLength={16}
                onChange={(e) => setCode(e.target.value.toUpperCase())}
              />
            </label>
            <label className="inline">
              <span>科目名称</span>
              <input
                value={name}
                placeholder="如 数据结构（不填就用代码）"
                maxLength={60}
                onChange={(e) => setName(e.target.value)}
              />
            </label>
            <label className="inline grow">
              <span>备注</span>
              <input
                value={note}
                placeholder="如 教材待补 / C++ 描述版"
                onChange={(e) => setNote(e.target.value)}
              />
            </label>
            <button type="button" onClick={() => void submit()} disabled={busy || !code.trim()}>
              {busy ? "处理中…" : "添加科目"}
            </button>
          </div>
        </details>
        {msg && <div className="alert okbox">{msg}</div>}
        {err && <div className="alert errbox">{err}</div>}

        <div className="subjgrid">
          {subjects.map((s) => (
            <article className={`subjcard${s.code === currentCourse ? " cur" : ""}`} key={s.code}>
              <header>
                <b>{s.name}</b>
                <span className="tag subj">{s.code}</span>
                {!s.textbook_ready && (
                  <span className="tag" title="还没有教材库">
                    待建库
                  </span>
                )}
              </header>

              <div className="stats">
                <div className="stat">
                  <b>{s.progress.learnedCount}</b>
                  <span>已学章</span>
                </div>
                <div className="stat">
                  <b>{s.progress.maxChapterNo ?? "—"}</b>
                  <span>当前章</span>
                </div>
                <div className="stat">
                  <b>{s.mistakes.total}</b>
                  <span>错题</span>
                </div>
                <div className="stat">
                  <b>{s.mistakes.unresolved}</b>
                  <span>未掌握</span>
                </div>
                <div className="stat">
                  <b>{s.habits}</b>
                  <span>习惯</span>
                </div>
              </div>

              {s.progress.gaps.length > 0 && (
                <p className="meta">⚠ 跳过未学：第 {s.progress.gaps.join("、")} 章</p>
              )}
              {s.note && <p className="meta">备注：{s.note}</p>}

              {editingCode === s.code && (
                <div className="row wrap">
                  <input
                    type="text"
                    value={editName}
                    maxLength={60}
                    placeholder="科目名称，如 大学物理"
                    style={{ width: 180 }}
                    onChange={(e) => setEditName(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && editName.trim()) void saveSubject(s.code);
                      if (e.key === "Escape") setEditingCode(null);
                    }}
                  />
                  <input
                    type="text"
                    value={editNote}
                    placeholder="备注（可空）"
                    style={{ width: 160 }}
                    onChange={(e) => setEditNote(e.target.value)}
                  />
                  <button
                    type="button"
                    className="primary"
                    disabled={busy || !editName.trim()}
                    onClick={() => void saveSubject(s.code)}
                  >
                    保存
                  </button>
                  <button type="button" disabled={busy} onClick={() => setEditingCode(null)}>
                    取消
                  </button>
                </div>
              )}

              <footer className="row">
                <button
                  type="button"
                  className={s.code === currentCourse ? "on" : ""}
                  disabled={s.code === currentCourse}
                  onClick={() => onPickCourse(s.code)}
                >
                  {s.code === currentCourse ? "当前科目" : "设为当前科目"}
                </button>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() =>
                    editingCode === s.code ? setEditingCode(null) : startEditSubject(s)
                  }
                >
                  {editingCode === s.code ? "取消改名" : "改名"}
                </button>
                <button
                  type="button"
                  className="danger"
                  disabled={busy}
                  onClick={() => void archive(s.code)}
                >
                  停用
                </button>
              </footer>
            </article>
          ))}
        </div>
      </section>

      {currentCourse && <Progress course={currentCourse} onChanged={onChanged} />}

      <HabitInputPanel
        subjects={subjects.map((s) => ({ code: s.code, name: s.name }))}
        onChanged={onChanged}
      />
    </div>
  );
}
