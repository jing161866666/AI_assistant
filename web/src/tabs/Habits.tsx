import HabitInputPanel from "../components/HabitInputPanel.tsx";
import type { SubjectSummary } from "../types.ts";

/**
 * 「我的习惯」：整体习惯独立成一页（左侧功能条）。
 * 包含自主填写习惯、各科投入占比、下载已有习惯与在用资源；
 * 各科自己的习惯在「科目与进度」里按科目查看。
 */
export default function Habits({
  subjects,
  onChanged,
}: {
  subjects: SubjectSummary[];
  onChanged: () => void;
}) {
  return (
    <div className="page">
      <HabitInputPanel
        subjects={subjects.map((s) => ({ code: s.code, name: s.name }))}
        onChanged={onChanged}
        fixedScope=""
        title="我的习惯（自主填写）"
      />
    </div>
  );
}
