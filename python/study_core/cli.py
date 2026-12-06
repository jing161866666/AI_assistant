"""命令行入口：初始化本地库、自检、启动服务。

单独把 `python/` 放到一个新仓库/新目录后，用这三条命令就能跑起来：

    python -m study_core.cli init      # 建库 + 导入内置校历 + 建科目目录
    python -m study_core.cli doctor    # 检查前端产物、教材库、模型 Key、数据表
    python -m study_core.cli serve     # 启动 Web（默认 8788 端口）

数据目录默认是 `data/`，可用 `--db` / 环境变量 `DB_PATH` 覆盖；
前端产物默认 `web/dist`（`WEB_DIST`），教材库默认 `data/textbook`（`TEXTBOOK_DIR`）。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .academic import SEU_CALENDAR, active_term as pick_term
from .db import open_store
from .llm import check_env, load_env_file
from .repo_term import active_term, import_calendar


def cmd_init(args: argparse.Namespace) -> int:
    db_path = Path(args.db or os.environ.get("DB_PATH") or "data/learner.db")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = open_store(db_path)
    try:
        term = pick_term(args.term)
        counts = import_calendar(store, term)
        print(f"✓ 已初始化 {db_path}")
        print(f"  学期：{term.name}（第 1 周周一 {term.start_date}，共 {term.total_weeks} 周）")
        print(f"  事件 {counts['events']} 条，教学日 {counts['teaching_days']} 天，节次 {len(store.q('SELECT * FROM class_slot'))} 节")
        print("  下一步：npm 前端产物放入 web/dist（或旧项目的 dist 拷过来），")
        print("          教材库放入 data/textbook/，.env 填模型 Key，然后 `python -m study_core.cli serve`")
        return 0
    finally:
        store.close()


def cmd_doctor(args: argparse.Namespace) -> int:
    db_path = Path(args.db or os.environ.get("DB_PATH") or "data/learner.db")
    dist = Path(os.environ.get("WEB_DIST") or "web/dist")
    textbook = Path(os.environ.get("TEXTBOOK_DIR") or "data/textbook")
    load_env_file(Path(".env"))

    ok = True
    print(f"Python: {sys.version.split()[0]}")
    print(f"数据库: {db_path}  {'✓' if db_path.exists() else '✗ 不存在（先跑 init）'}")
    ok &= db_path.exists()

    if db_path.exists():
        store = open_store(db_path)
        try:
            tables = len(store.q("SELECT name FROM sqlite_master WHERE type='table'"))
            term_count = int(store.one("SELECT COUNT(*) c FROM term")["c"])
            subject_count = int(store.one("SELECT COUNT(*) c FROM subject")["c"])
            print(f"数据表: {tables} 张；学期 {term_count} 个；科目 {subject_count} 门")
            if term_count:
                t = active_term(store)
                print(f"当前学期: {t.name}（{t.start_date}，{t.total_weeks} 周）")
            else:
                ok = False
                print("⚠ 没有学期：先跑 init")
        finally:
            store.close()

    index = dist / "index.html"
    print(f"前端产物: {dist}  {'✓' if index.exists() else '✗ 没有 index.html（界面不可用，API 仍可用）'}")
    if index.exists():
        print(f"  资源目录: {'✓' if (dist / 'assets').exists() else '✗ 缺 assets'}")

    dbs = list(textbook.glob("*.db")) if textbook.exists() else []
    print(f"教材库: {textbook}  共 {len(dbs)} 个 .db（0 个时检索/题库不可用）")

    env = check_env()
    print(f"模型 Key: {'✓ 已配置' if env['ok'] else '✗ 缺 ' + ', '.join(env['missing'])}")
    for w in env["warns"]:
        print(f"  提示: {w}")

    try:
        import fastapi  # noqa: F401
        import uvicorn  # noqa: F401

        print("Web 依赖: ✓ fastapi / uvicorn")
    except ImportError:
        print("Web 依赖: ✗ 缺 fastapi/uvicorn（pip install fastapi uvicorn）")
        ok = False

    print(
        "\n结论："
        + (
            "可以独立运行（API + 界面）"
            if ok and index.exists()
            else "API 可以独立运行；界面还需要 web/dist 构建产物"
            if ok
            else "还有缺项，见上面 ✗"
        )
    )
    return 0 if ok else 1


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    os.environ.setdefault("DB_PATH", args.db or "data/learner.db")
    host = args.host
    print(f"http://{host}:{args.port}/")
    uvicorn.run(
        "study_core.webapi:create_default_web_app",
        factory=True,
        host=host,
        port=args.port,
    )
    return 0


def cmd_build_course(args: argparse.Namespace) -> int:
    from .llm import LlmClient
    from .textbook_build import build_course_db

    course_dir = Path(args.dir or "课程") / args.course
    if not course_dir.exists():
        print(f"✗ 课程文件夹不存在：{course_dir}")
        return 1
    embed = None
    if not args.no_embed:
        client = LlmClient()
        embed = lambda texts: client.embed(texts)  # noqa: E731
    learner_db = Path(args.db or os.environ.get("DB_PATH") or "data/learner.db")
    try:
        result = build_course_db(
            course_dir=course_dir,
            code=args.code,
            name=args.name or args.course,
            out_dir=Path(args.out or "data/textbook"),
            embed=embed,
            dry_run=args.dry_run,
            learner_db=learner_db if learner_db.exists() else None,
        )
    except Exception as e:
        print(f"✗ 建库失败：{e}")
        return 1
    for n in result.get("notes") or []:
        print(f"  {n}")
    for s in result.get("skipped") or []:
        print(f"  ⚠ {s}")
    if result.get("dry_run"):
        print(f"(dry-run) 将入库 {result['chunks']} 片、{result['chapters']} 章，未调用 embedding、未写文件。")
        return 0
    if result.get("empty"):
        print(f"⚠ 没有任何可入库的正文，只建了空库：{result['file']}")
        return 0
    print(f"✓ {result['file']}")
    print(
        f"  章节 {result['chapters']} / 切片 {result['chunks']} / 向量 {result['vectors']} 条（维度 {result['dim']}）"
    )
    return 0


def cmd_build_all(args: argparse.Namespace) -> int:
    from .llm import LlmClient
    from .textbook_build import build_all

    embed = None
    if not args.no_embed:
        client = LlmClient()
        embed = lambda texts: client.embed(texts)  # noqa: E731
    learner_db = Path(args.db or os.environ.get("DB_PATH") or "data/learner.db")
    results = build_all(
        course_root=Path(args.dir or "课程"),
        out_dir=Path(args.out or "data/textbook"),
        embed=embed,
        learner_db=learner_db if learner_db.exists() else None,
    )
    for r in results:
        if r.get("skipped"):
            print(f"- {r['folder']}({r['code']})：{r['reason']}")
        elif r.get("error"):
            print(f"✗ {r['folder']}({r['code']})：{r['error']}")
        else:
            print(f"✓ {r['folder']}({r['code']})：切片 {r.get('chunks', 0)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="study_core", description="AI 学习伙伴 · Python 后端")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="建库并导入内置校历")
    p_init.add_argument("--db", help="learner.db 路径（默认 data/learner.db）")
    p_init.add_argument("--term", help=f"学期名（可选：{'、'.join(t.name for t in SEU_CALENDAR['terms'])}）")
    p_init.set_defaults(func=cmd_init)

    p_doctor = sub.add_parser("doctor", help="自检：数据、前端产物、教材库、模型 Key")
    p_doctor.add_argument("--db")
    p_doctor.set_defaults(func=cmd_doctor)

    p_serve = sub.add_parser("serve", help="启动 Web 服务")
    p_serve.add_argument("--db")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=int(os.environ.get("PORT") or 8788))
    p_serve.set_defaults(func=cmd_serve)

    p_course = sub.add_parser("build-course", help="从 课程/<简称>/ 建一个教材库")
    p_course.add_argument("--course", required=True, help="课程文件夹名，如 人智导论")
    p_course.add_argument("--code", required=True, help="科目代码，如 AI")
    p_course.add_argument("--name", help="显示名（默认同文件夹名）")
    p_course.add_argument("--dir", help="课程根目录（默认 课程）")
    p_course.add_argument("--out", help="输出目录（默认 data/textbook）")
    p_course.add_argument("--db", help="建完后把科目绑到该库的 learner.db 路径")
    p_course.add_argument("--dry-run", action="store_true", help="只统计，不写文件、不向量化")
    p_course.add_argument("--no-embed", action="store_true", help="不调用 embedding（只建 FTS 库）")
    p_course.set_defaults(func=cmd_build_course)

    p_all = sub.add_parser("build-all", help="按内置映射批量建国标课程库")
    p_all.add_argument("--dir")
    p_all.add_argument("--out")
    p_all.add_argument("--db")
    p_all.add_argument("--no-embed", action="store_true")
    p_all.set_defaults(func=cmd_build_all)

    args = parser.parse_args(argv)
    load_env_file(Path(".env"))
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
