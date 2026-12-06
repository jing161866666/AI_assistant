"""接口冒烟：用真实 learner.db 的副本跑一遍 FastAPI（不启动端口）。

运行（在仓库根目录或 python/ 下都行）：
    python python/examples/api_smoke.py
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "python"))

from fastapi.testclient import TestClient  # noqa: E402

from study_core.api import create_app  # noqa: E402
from study_core.db import open_store  # noqa: E402


def main() -> None:
    src = ROOT / "data" / "learner.db"
    if not src.exists():
        print("没有 data/learner.db：先跑一次应用或 npm run init-db 再来")
        return

    tmp = Path(tempfile.mkdtemp())
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(src) + suffix)
        if p.exists():
            shutil.copy(p, tmp / ("learner.db" + suffix))

    store = open_store(tmp / "learner.db")
    try:
        client = TestClient(create_app(store, textbook_dir=ROOT / "data" / "textbook"))
        health = client.get("/api/health").json()
        print("health:", health["ok"], "| tables:", health["tables"])

        week = client.get("/api/week").json()
        print(f"week: {week['start']} ~ {week['end']}（第 {week['week']} 周）")
        for day in week["days"]:
            titles = "、".join(o["title"] for o in day["occurrences"]) or "无课"
            print(f"  {day['date']}  {titles}  | 空档 {len(day['free'])} 段")

        subjects = client.get("/api/subjects").json()
        print("subjects:", "、".join(f"{s['code']}={s['name']}" for s in subjects[:3]))

        search = client.get(
            "/api/search", params={"file": "course-phy.db", "q": "薄膜干涉"}
        ).json()
        print("search:", [(h["chapter"], h["score"]) for h in search["hits"][:3]])
    finally:
        store.close()


if __name__ == "__main__":
    main()
