"""手动执行一次真实图书资料查询（开发/冒烟工具，不在生产 API 中暴露）。

用法（在 app/backend 下）：
  # 隔离数据目录（推荐冒烟，不污染 data/library.sqlite3）
  .venv\\Scripts\\python.exe tools\\lookup_once.py --isbn 9787117363310 --data-dir ..\\..\\tmp\\lookup_smoke

  # 直接用主库 / 主 covers 目录
  .venv\\Scripts\\python.exe tools\\lookup_once.py --isbn 9787117363310

  # 对已有书目/任务执行
  .venv\\Scripts\\python.exe tools\\lookup_once.py --edition-id 5
  .venv\\Scripts\\python.exe tools\\lookup_once.py --job-id 12

说明：
- 真实调用会产生费用（Search API 0.005 元/次 + 模型 token 估算）；只做少量冒烟，不要循环调用；
- API Key 只从 .env / 环境变量读取（settings.deepseek_api_key），本工具不接受也不打印 Key；
- --data-dir 会设置 DATA_DIR（数据库与 covers 都在该目录下，首次会建表并写入种子分类/标签等）；
- 使用 worker 的真实领取/执行/重试/预算逻辑（run_once），便于验证端到端链路。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tools/lookup_once.py",
        description="一架书 · 手动执行一次真实图书资料查询（DeepSeek；会按量计费；不打印 Key）",
    )
    parser.add_argument("--isbn", default=None, help="ISBN-13（或 ISBN-10，自动归一化）")
    parser.add_argument("--edition-id", type=int, default=None, help="对已有书目发起重新查询（新建 job）")
    parser.add_argument("--job-id", type=int, default=None, help="直接执行已有 queued 任务（忽略 run_after）")
    parser.add_argument("--title-hint", default=None, help="可选书名提示（仅辅助检索，不覆盖 ISBN 核对）")
    parser.add_argument("--raw-barcode", default=None, help="原始扫描条码（默认等于 ISBN）")
    parser.add_argument("--mode", choices=["search_api", "web_tools"], default=None, help="查询模式（默认取 AI 设置）")
    parser.add_argument("--data-dir", default=None, help="隔离数据目录（DB 与 covers 都在此目录；设置 DATA_DIR）")
    parser.add_argument("--db", default=None, help="可选：SQLite 数据库文件路径（覆盖 DATA_DIR 下的默认 DB）")
    parser.add_argument("--no-cover", action="store_true", help="跳过封面抓取（更快，但 cover_path 为空）")
    parser.add_argument("--poll-seconds", type=float, default=0.0, help="仅 --job-id 重试时：等待重试的轮询秒数（默认不等待）")
    return parser


def _configure_env(args: argparse.Namespace) -> None:
    """在 import app.* 之前覆盖 DATA_DIR / DATABASE_URL（settings 在导入时读取）。"""
    if args.data_dir:
        p = Path(args.data_dir)
        if not p.is_absolute():
            p = (Path.cwd() / p).resolve()
        os.environ["DATA_DIR"] = str(p)
    if args.db:
        p = Path(args.db)
        if not p.is_absolute():
            p = (Path.cwd() / p).resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        os.environ["DATABASE_URL"] = "sqlite:///" + p.as_posix()


def _print_usage_and_result(db, job_id: int, *, show_usage: bool = True) -> None:  # noqa: ANN001
    from sqlalchemy import select

    from app.db import utcnow
    from app.models import AiUsage, Edition, Job, LookupResult
    from app.services import rules

    job = db.get(Job, job_id)
    if job is None:
        print("job 不存在:", job_id)
        return
    edition = db.get(Edition, job.target_id) if job.target_id else None
    result = job.result_json if isinstance(job.result_json, dict) else {}
    lr = db.scalar(
        select(LookupResult).where(LookupResult.job_id == job.id).order_by(LookupResult.id.desc()).limit(1)
    )
    print("== 查询结果 ==")
    print(
        f"job: id={job.id} status={job.status} attempts={job.attempts}/{job.max_attempts} "
        f"error={job.error or '-'} created_at={job.created_at} started_at={job.started_at} finished_at={job.finished_at}"
    )
    if edition is not None:
        authors = rules.get_authors(edition)
        authors_text = "、".join(f"{a['name']}（{a['role']}）" for a in authors) or "-"
        cat = edition.category
        if cat is not None and cat.parent is not None:
            cat_text = f"{cat.parent.name} / {cat.name}"
        elif cat is not None:
            cat_text = cat.name
        else:
            cat_text = "-"
        tags = []
        for link in edition.tag_links or []:
            if link.tag is not None and link.tag.name not in tags:
                tags.append(link.tag.name)
        print(
            f"edition: id={edition.id} isbn13={edition.isbn13} isbn10={edition.isbn10} raw_isbn={edition.raw_isbn} "
            f"info_status={edition.info_status} auto_filled={edition.auto_filled} version={edition.version}"
        )
        print(f"  title={edition.title!r} edition_statement={edition.edition_statement!r}")
        print(f"  authors={authors_text} publisher={edition.publisher!r} publish_date={edition.publish_date!r}")
        print(
            f"  binding={edition.binding!r} pages={edition.pages!r} price={edition.price!r} language={edition.language!r} "
            f"set={edition.book_set.name if edition.book_set is not None else None!r}"
        )
        print(f"  category={cat_text!r} tags={tags}")
        print(
            f"  missing_fields={edition.missing_fields_json} conflicts={edition.conflicts_json} "
            f"candidates={len(edition.candidates_json or [])}"
        )
        print(
            f"  sources={len(edition.sources_json or [])} search_evidence={len(edition.search_evidence_json or [])} "
            f"cover_path={edition.cover_path!r} cover_source_url={edition.cover_source_url!r}"
        )
        if edition.cover_path:
            try:
                from app.config import get_settings as _gs
                from PIL import Image as _Image

                cover_file = _gs().covers_path / Path(edition.cover_path).name
                if cover_file.is_file():
                    with _Image.open(cover_file) as _im:
                        print(
                            f"  cover_file: {cover_file.name} size={_im.width}x{_im.height} "
                            f"format={_im.format} bytes={cover_file.stat().st_size}"
                        )
                else:
                    print(f"  cover_file: 缺失（{cover_file}）")
            except Exception as exc:  # noqa: BLE001
                print(f"  cover_file: 读取失败（{type(exc).__name__}）")
        print(f"  toc_entries={len(edition.toc_json or [])} description_chars={len(edition.description or '')} ai_summary_chars={len(edition.ai_summary or '')}")
        if edition.conflicts_json or edition.candidates_json:
            print(f"  conflicts_detail={edition.conflicts_json}")
            print(f"  candidates_detail={edition.candidates_json}")
    if lr is not None:
        validation = lr.validation_json or {}
        warnings = validation.get("warnings") or []
        print(
            f"lookup_result: id={lr.id} status={lr.status} mode={lr.mode} prompt_version={lr.prompt_version} "
            f"duration_ms={lr.duration_ms} cost_estimate={lr.cost_estimate} sources={len(lr.sources_json or [])}"
        )
        print(
            f"  match_status={validation.get('match_status')} model_match_status={validation.get('model_match_status')} "
            f"isbn_mismatch={validation.get('isbn_mismatch')} evidence_ok={validation.get('evidence_ok')} "
            f"core_sources_ok={validation.get('core_sources_ok')} reasons={validation.get('needs_review_reasons')}"
        )
        print(f"  facts_written={validation.get('facts_written')} facts_kept={validation.get('facts_kept')}")
        print(f"  warnings({len(warnings)}):")
        for w in warnings:
            if isinstance(w, dict):
                print(f"    - [{w.get('code')}] {w.get('message')}")
        cover = validation.get("cover") or {}
        if cover:
            print(
                f"  cover: pages={cover.get('attempted_pages')} images={cover.get('attempted_images')} "
                f"downloaded={cover.get('downloaded')} kept_existing={cover.get('kept_existing')} "
                f"source_page={cover.get('source_page_url')}"
            )
    if show_usage:
        rows = db.scalars(select(AiUsage).where(AiUsage.job_id == job.id).order_by(AiUsage.id)).all()
        if rows:
            print("ai_usage:")
            total = 0.0
            for r in rows:
                total += float(r.cost_estimate or 0)
                print(
                    f"  - purpose={r.purpose} model={r.model} in={r.input_tokens} out={r.output_tokens} "
                    f"cached={r.cached_tokens} reasoning={r.reasoning_tokens} search_requests={r.search_requests} "
                    f"cost={r.cost_estimate} tier={(r.price_snapshot_json or {}).get('tier')}"
                )
            print(f"  total_cost_estimate={round(total, 6)}")
        else:
            print("ai_usage: （无）")
    if result:
        print(f"job.result_json: {result}")


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if not args.isbn and args.edition_id is None and args.job_id is None:
        _build_parser().error("请提供 --isbn、--edition-id 或 --job-id 之一")
    _configure_env(args)

    # 延迟导入：确保 DATA_DIR/DATABASE_URL 在 app.config 读取前已设置
    import logging

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    from sqlalchemy import select

    from app import worker
    from app.config import get_settings
    from app.db import Base, SessionLocal, engine, utcnow
    from app.models import Job
    from app.services import prompts
    from app.services.budget import enqueue_lookup_job
    from app.services.isbn import isbn13_to_isbn10, validate_isbn

    settings = get_settings()
    print(f"数据目录: {settings.data_path}")
    print(f"数据库: {settings.db_path}")
    print(f"封面目录: {settings.covers_path}")
    print(
        f"模型: {settings.deepseek_model} | 模式: {args.mode or settings.lookup_mode} | "
        f"API Key 已配置: {bool(settings.deepseek_api_key)}"
    )

    isolated = bool(args.data_dir or args.db)
    Base.metadata.create_all(bind=engine)
    if isolated:
        # 隔离库首次使用：写入种子分类/标签/设置/账号等，便于分类与标签生效
        from app.seed import seed_all

        created = seed_all()
        print(f"隔离库种子: {created}")

    db = SessionLocal()
    try:
        job_id = args.job_id
        if job_id is None:
            if args.edition_id is not None:
                from app.models import Edition

                edition = db.get(Edition, args.edition_id)
                if edition is None:
                    print(f"书目不存在: {args.edition_id}")
                    return 2
            else:
                raw = args.raw_barcode or args.isbn
                validation = validate_isbn(args.isbn)
                if not validation.valid or not validation.isbn13:
                    print(f"ISBN 无效: {args.isbn}（{validation.error_message}）")
                    return 2
                from app.models import Edition

                isbn13 = validation.isbn13
                raw_keep = (validation.raw_isbn or raw or isbn13).strip()
                edition = Edition(
                    isbn13=isbn13,
                    isbn10=validation.isbn10 or isbn13_to_isbn10(isbn13),
                    raw_isbn=raw_keep,
                    info_status="querying",
                    language="zh-CN",
                )
                db.add(edition)
                db.flush()
                from app.services.rules import compute_missing_fields

                edition.missing_fields_json = compute_missing_fields(edition)
                print(f"新建书目: edition_id={edition.id} isbn13={isbn13}")
            job, created, budget_paused = enqueue_lookup_job(
                db,
                edition,
                title_hint=(args.title_hint or None),
                mode=args.mode,
            )
            if budget_paused or job is None:
                print("首次建库预算已用完，未创建查询任务；请提高预算后重试")
                return 3
            db.commit()
            job_id = job.id
            print(f"已入队任务: job_id={job_id} created={created} mode={(job.payload_json or {}).get('mode')}")

        # 用 worker 的真实执行链路（含预算检查/重试/失败写回）
        results = worker.run_once(
            settings=settings,
            job_id=job_id,
            session_factory=SessionLocal,
            cover_enabled=not args.no_cover,
            max_jobs=1,
        )
        for res in results:
            worker._print_result(res)

        # --job-id 命中的是重试排队中的任务时，可选等待重试
        if args.poll_seconds and args.poll_seconds > 0 and results and results[0].get("retry_scheduled"):
            import time

            deadline = time.monotonic() + float(args.poll_seconds)
            while time.monotonic() < deadline:
                time.sleep(min(1.0, max(0.1, float(settings.worker_poll_interval or 1.0))))
                more = worker.run_once(
                    settings=settings,
                    session_factory=SessionLocal,
                    cover_enabled=not args.no_cover,
                    max_jobs=5,
                )
                if not more:
                    continue
                for res in more:
                    worker._print_result(res)
                if not any(r.get("retry_scheduled") for r in more):
                    break

        db.expire_all()
        _print_usage_and_result(db, job_id)
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
