import { useCallback, useEffect, useState } from "react";
import { api } from "../api.ts";
import type { TimetableCourse } from "../types.ts";

/** 科目页顶部的 AI 辅助授权区：未勾选的科目不参与 AI 分流/进度/错题。 */
export default function AiSubjectsPanel({ onChanged }: { onChanged: () => void }) {
  const [courses, setCourses] = useState<TimetableCourse[]>([]);
  const [selected, setSelected] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);

  const load = useCallback(async (): Promise<void> => {
    try {
      const r = await api.aiSubjects();
      setCourses(r.courses);
      setSelected(r.selected);
    } catch (e) {
      setErr((e as Error).message);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const toggle = (code: string): void => {
    setSelected((prev) => (prev.includes(code) ? prev.filter((c) => c !== code) : [...prev, code]));
  };

  const save = async (): Promise<void> => {
    setBusy(true);
    setErr(null);
    setMsg(null);
    try {
      const r = await api.setAiSubjects(selected);
      setCourses(r.courses);
      setSelected(r.selected);
      setMsg(r.message);
      onChanged();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="panel">
      <div className="row between">
        <h2>AI 辅助科目</h2>
      </div>
      {courses.length > 0 && (
        <div className="chips">
          {courses.map((c) => (
            <button
              type="button"
              key={c.code}
              className={`chip${selected.includes(c.code) ? " on" : ""}`}
              onClick={() => toggle(c.code)}
              title={c.textbook_ready ? "知识库已就绪" : "可以先勾选，稍后再建教材库"}
            >
              {selected.includes(c.code) ? "✓ " : ""}
              {c.name}
              {c.textbook_ready ? "" : "（待建库）"}
            </button>
          ))}
        </div>
      )}
      <div className="row">
        <button type="button" className="primary" onClick={() => void save()} disabled={busy}>
          {busy ? "保存中…" : "保存勾选"}
        </button>
      </div>
      {msg && <div className="alert okbox">{msg}</div>}
      {err && <div className="alert errbox">{err}</div>}
    </section>
  );
}
