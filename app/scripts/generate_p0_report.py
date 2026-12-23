"""根据数据库中的 P0 验证结果生成 Markdown 报告与 Excel 记录。

用法（在任意目录）：
  app\\backend\\.venv\\Scripts\\python.exe app\\scripts\\generate_p0_report.py [--batch-id 1] [--out app\\docs\\A01-入库验证报告.md]
  （原 7 类批次可输出到 app\\docs\\P0-验证报告.md）

说明：
- 只在真实样本核对后使用；未满足样本完成条件时报告会明确写“进行中”，不会提前宣告通过。
- 支持两种批次：原 7 类×50 本（category）与 A01 全部入库书籍按架层顺序验证（shelf，样本量=该层唯一书目数）。
- 不会输出 API Key/会话密钥；金额均为估算。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

APP_ROOT = Path(__file__).resolve().parents[1]
BACKEND = APP_ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from sqlalchemy import func, select  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.constants import (  # noqa: E402
    APP_VERSION,
    CORE_FIELDS,
    DEFAULT_TIMEZONE,
    INFO_STATUS_LABELS,
    P0_SAMPLE_TYPES,
    P0_TARGET_TOTAL,
)
from app.db import SessionLocal  # noqa: E402
from app.models import Edition, P0Sample, ScanEntry, ScanSession  # noqa: E402
from app.services.budget import get_ai_settings  # noqa: E402
from app.services.p0 import (  # noqa: E402
    export_xlsx_bytes,
    get_active_batch,
    get_batch_detail,
    list_batches,
)


def bj(dt: datetime | None) -> str:
    if dt is None:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo(DEFAULT_TIMEZONE)).strftime("%Y-%m-%d %H:%M")


def pct(v: float | None) -> str:
    return "—" if v is None else f"{v * 100:.1f}%"


def money(v: float | None) -> str:
    return "—" if v is None else f"¥{v:.4f}"


def verdict(v) -> str:
    return {True: "版本正确", False: "版本错误/未找到", None: "未核对"}.get(v, "未核对")


def sample_status(s: dict) -> str:
    return {
        "pending": "查询中",
        "ready": "待核对",
        "failed": "查询失败",
        "verified": "已核对",
    }.get(s.get("status"), s.get("status", "—"))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch-id", type=int, default=None)
    parser.add_argument("--out", default=str(APP_ROOT / "docs" / "P0-验证报告.md"))
    args = parser.parse_args()

    settings = get_settings()
    with SessionLocal() as db:
        batch = None
        if args.batch_id:
            from app.models import P0Batch

            batch = db.get(P0Batch, args.batch_id)
        else:
            batch = get_active_batch(db)
            if batch is None:
                batches = list_batches(db)
                if not batches:
                    print("没有 P0 批次；请先在应用中创建/初始化。")
                    return
                from app.models import P0Batch

                batch = db.get(P0Batch, batches[0]["id"])
        if batch is None:
            print("未找到 P0 批次")
            return
        detail = get_batch_detail(db, batch.id)
        ai = get_ai_settings(db)
        # 真机/浏览器信息（仅 User-Agent 与 device_id，无敏感数据）
        if detail.get("mode") == "shelf" and detail.get("shelf_level_code"):
            # A01 入库验证通过连续录入完成，不关联 p0_batch_id；按目标层统计连续录入会话
            session_stmt = (
                select(ScanSession.user_agent, ScanSession.device_id, func.count(ScanEntry.id))
                .join(ScanEntry, ScanEntry.session_id == ScanSession.id)
                .where(
                    ScanSession.mode == "continuous",
                    ScanSession.target_level_code == detail["shelf_level_code"],
                )
            )
        else:
            session_stmt = (
                select(ScanSession.user_agent, ScanSession.device_id, func.count(ScanEntry.id))
                .join(ScanEntry, ScanEntry.session_id == ScanSession.id)
                .where(ScanSession.p0_batch_id == batch.id)
            )
        session_rows = db.execute(
            session_stmt.group_by(ScanSession.user_agent, ScanSession.device_id).order_by(
                func.count(ScanEntry.id).desc()
            )
        ).all()
        # 人工干预构成与敏感性分析（仅用于报告解读，不改变系统判定口径）
        sample_edition_rows = db.execute(
            select(P0Sample, Edition)
            .join(Edition, P0Sample.edition_id == Edition.id, isouter=True)
            .where(P0Sample.batch_id == batch.id)
        ).all()
        intervention_analysis = {
            "verified": 0,
            "intervention": 0,
            "needs_review": 0,
            "pending": 0,
            "pending_edition_only": 0,
            "not_found": 0,
            "failed": 0,
            "manual_or_override_on": 0,
            "override_off": 0,
            "override_off_edition_only": 0,
            "edition_only_correct_needing": 0,
            "alt_intervention_rate": None,
        }
        for sample_row, edition_row in sample_edition_rows:
            if sample_row.correct_version is None:
                continue
            a = intervention_analysis
            a["verified"] += 1
            snapshot = sample_row.info_status_snapshot
            if snapshot is None and sample_row.error:
                snapshot = "failed"
            missing = []
            raw_missing = edition_row.missing_fields_json if edition_row is not None else None
            if raw_missing:
                if isinstance(raw_missing, str):
                    try:
                        missing = list(json.loads(raw_missing))
                    except (TypeError, ValueError):
                        missing = []
                elif isinstance(raw_missing, (list, tuple)):
                    missing = list(raw_missing)
            core_missing = [f for f in CORE_FIELDS if f in missing]
            is_edition_only = core_missing == ["edition_statement"]
            if snapshot == "needs_review":
                a["needs_review"] += 1
            elif snapshot == "pending_info":
                a["pending"] += 1
                if is_edition_only:
                    a["pending_edition_only"] += 1
                    if sample_row.intervention_required and sample_row.correct_version:
                        a["edition_only_correct_needing"] += 1
            elif snapshot == "not_found":
                a["not_found"] += 1
            elif snapshot == "failed":
                a["failed"] += 1
            if sample_row.intervention_required:
                a["intervention"] += 1
                if sample_row.auto_completed:
                    a["manual_or_override_on"] += 1
            else:
                if snapshot and snapshot != "complete":
                    a["override_off"] += 1
                    if snapshot == "pending_info" and is_edition_only:
                        a["override_off_edition_only"] += 1
        if intervention_analysis["verified"] > 0:
            alt_num = intervention_analysis["intervention"] - intervention_analysis["edition_only_correct_needing"]
            alt_num = max(0, alt_num)
            intervention_analysis["alt_intervention_rate"] = alt_num / intervention_analysis["verified"]
        xlsx = export_xlsx_bytes(detail)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    report_mode = detail.get("mode") or "category"
    shelf_level = detail.get("shelf_level_code")
    is_shelf = report_mode == "shelf"
    target_total = int(detail.get("target_total") or P0_TARGET_TOTAL)
    xlsx_prefix = f"{shelf_level}入库验证" if is_shelf else "P0验证"
    xlsx_path = out_path.parent / f"{xlsx_prefix}记录-batch{batch.id}.xlsx"
    xlsx_path.write_bytes(xlsx)

    metrics = detail["metrics"]
    conclusion = detail["conclusion"]
    counts = detail["counts"]
    types = detail["types"]
    samples = detail["samples"]
    generated = datetime.now(timezone.utc)

    lines: list[str] = []
    lines.append(
        f"# 「一架书」{shelf_level} 入库验证报告"
        if is_shelf
        else "# 「一架书」P0 真实验证报告"
    )
    lines.append("")
    lines.append(f"> 生成时间（北京时间）：{bj(generated)}  ")
    lines.append(f"> 批次：{batch.name}（ID {batch.id}，状态 {batch.status}）  ")
    lines.append(f"> 样本录入：{counts['total_scanned']} / {target_total}；已核对：{counts['verified']} / {target_total}  ")
    if is_shelf:
        lines.append(
            f"> 验证范围：{shelf_level} 层全部在架实体册（{detail.get('shelf_copies_count') if detail.get('shelf_copies_count') is not None else '—'} 册）对应的唯一书目；"
            f"按层内 `shelf_order`（扫码入库顺序）排列，共 {target_total} 个验证样本  "
        )
    lines.append(f"> 系统版本：{APP_VERSION}；模型：{settings.deepseek_model}；查询模式：`{ai['lookup_mode']}`；金额均为估算")
    lines.append("")
    lines.append("## 一、结论摘要")
    lines.append("")
    lines.append(f"**{conclusion['title']}**")
    lines.append("")
    lines.append(f"- 判定状态：`{conclusion['status']}`（eligible = {str(conclusion['eligible']).lower()}）")
    lines.append(f"- ISBN 接口建议：`{conclusion['isbn_api']}`")
    lines.append(f"- 摘要：{conclusion['summary']}")
    lines.append(f"- 建议：{conclusion['recommendation']}")
    lines.append("")
    if conclusion["status"] == "in_progress":
        if is_shelf:
            lines.append(f"> ⚠️ 当前尚未完成 {shelf_level} 全部入库样本核对，以上不是最终结论；不得据此宣告通过。")
        else:
            lines.append("> ⚠️ 当前尚未完成 50 本样本核对，以上不是最终结论；不得据此宣告 P0 通过。")
        lines.append("")

    lines.append("## 二、验收指标")
    lines.append("")
    lines.append("| 指标 | 目标 | 实际 | 是否达标 |")
    lines.append("|---|---:|---:|---|")
    for crit in conclusion["criteria"]:
        actual = crit["actual"]
        if crit["key"] in ("correct_version_rate", "intervention_rate"):
            actual_text = pct(actual)
        elif crit["key"] == "avg_cost_cny":
            actual_text = money(actual)
        elif actual is None:
            actual_text = "—"
        else:
            actual_text = str(actual)
        verdict_text = "待定" if conclusion["status"] == "in_progress" else ("达标" if crit["met"] else "未达标")
        lines.append(f"| {crit['label']} | {crit['target']} | {actual_text} | {verdict_text} |")
    lines.append("")
    lines.append("补充观察（不直接决定 P0 通过，但用于评估方案质量与后续优化）：")
    lines.append("")
    lines.append("| 观察项 | 结果 |")
    lines.append("|---|---:|")
    lines.append(f"| 已录入 / 已核对 | {counts['total_scanned']} / {counts['verified']} |")
    lines.append(f"| 查询完成（含失败） | {metrics['lookup_done_count']} |")
    lines.append(f"| 查询中 | {counts['pending_lookup']} |")
    lines.append(f"| 查询失败 | {counts['failed']} |")
    lines.append(f"| 自动完善率（已出结果样本） | {pct(metrics['auto_complete_rate'])} |")
    lines.append(f"| 来源可追溯率 | {pct(metrics['evidence_rate'])} |")
    lines.append(f"| 关键字段有来源率 | {pct(metrics['core_source_rate'])} |")
    lines.append(f"| 封面获取率 | {pct(metrics['cover_rate'])} |")
    lines.append(f"| 目录获取率 | {pct(metrics['toc_rate'])} |")
    lines.append(f"| 版本错误总数 | {metrics['wrong_version_count']} |")
    lines.append(f"| 自动写入且版本错误 | {metrics['wrong_auto_accepted_count']} |")
    lines.append(f"| 总估算费用 | {money(metrics['total_cost_cny'])} |")
    lines.append(f"| 平均单本费用 | {money(metrics['avg_cost_cny'])} |")
    lines.append(f"| 平均查询耗时 | {str(metrics['avg_duration_ms']) + ' ms' if metrics['avg_duration_ms'] is not None else '—'} |")
    lines.append("")
    lines.append("书目信息状态分布：" + "，".join(
        f"{INFO_STATUS_LABELS.get(k, k)} {v}" for k, v in metrics["status_distribution"].items()
    ))
    lines.append("")

    a = intervention_analysis
    lines.append("### 人工干预构成与敏感性（辅助解读）")
    lines.append("")
    if a["verified"] == 0:
        lines.append("（尚无已核对样本，待核对后生成。）")
        lines.append("")
    else:
        lines.append("| 人工干预构成（已核对样本） | 数量 |")
        lines.append("|---|---:|")
        lines.append(f"| 已核对样本 | {a['verified']} |")
        lines.append(f"| **最终需人工干预** | **{a['intervention']}** |")
        lines.append(f"| — 系统判为待核对 | {a['needs_review']} |")
        lines.append(f"| — 系统判为待补充（其中仅缺版次 {a['pending_edition_only']}） | {a['pending']} |")
        lines.append(f"| — 系统判为未匹配 | {a['not_found']} |")
        lines.append(f"| — 查询失败 | {a['failed']} |")
        lines.append(f"| — 原已完善，人工编辑/手动开启干预 | {a['manual_or_override_on']} |")
        lines.append(f"| 人工关闭干预（系统曾标记需干预） | {a['override_off']}（其中仅缺版次 {a['override_off_edition_only']}） |")
        lines.append("")
        lines.append(
            "> 口径说明：系统结论使用成员核对后的最终 `intervention_required`，不会因本节分析自动改变。"
            "敏感性仅用于解释“缺版次”对干预率的影响："
            f"若“仅缺版次且其余核心齐全、版本正确”的 {a['edition_only_correct_needing']} 本不计入干预，"
            f"则干预率为 {pct(a['alt_intervention_rate'])}（当前系统口径为 {pct(metrics['intervention_rate'])}）。"
            "是否应视为干预，应以成员实际核对时是否做了额外修改/查证为准；报告中保留原始记录。"
        )
        lines.append("")

    if is_shelf:
        lines.append(f"## 三、{shelf_level} 入库验证范围")
        lines.append("")
        lines.append(
            f"样本来自 {shelf_level} 层全部在架实体册（{detail.get('shelf_copies_count') if detail.get('shelf_copies_count') is not None else '—'} 册），"
            f"按层内 `shelf_order` 顺序生成 {target_total} 个唯一书目验证样本；同书多册只生成一个样本。"
            "不再按 7 类挑选书籍，也不要求凑满 50 本；实际样本量即本表目标数量。"
        )
        lines.append("")
    else:
        lines.append("## 三、样本完成情况（7 类）")
        lines.append("")
    lines.append("| 样本类型 | 目标 | 已录入 | 已核对 | 剩余目标 |")
    lines.append("|---|---:|---:|---:|---:|")
    for t in types:
        lines.append(
            f"| {t['label']} | {t['target']} | {t['scanned']} | {t['verified']} | {max(0, t['target'] - t['verified'])} |"
        )
    lines.append("")

    lines.append("## 四、逐本核对明细")
    lines.append("")
    lines.append("| # | 类型 | ISBN | AI 书名（版次） | AI 作者 / 出版社 / 日期 | 状态 | 核对结果 | 需人工干预 | 费用 | 耗时(ms) | 来源/封面/目录 | 备注 |")
    lines.append("|---:|---|---|---|---|---|---|---|---:|---:|---|---|")
    for idx, s in enumerate(samples, start=1):
        authors = "、".join(a.get("name", "") for a in (s.get("ai_authors") or []))
        pub = " / ".join(x for x in [authors, s.get("ai_publisher") or "", s.get("ai_publish_date") or ""] if x)
        ai_title = (s.get("ai_title") or "（未填）") + (f"（{s['ai_edition_statement']}）" if s.get("ai_edition_statement") else "")
        flags = "".join([
            "源" if s.get("evidence_ok") else "-",
            "封" if s.get("cover_obtained") else "-",
            "目" if s.get("toc_obtained") else "-",
        ])
        note = (s.get("verification_note") or "").replace("|", "\\|").replace("\n", " ")
        if s.get("error"):
            note = (note + " " if note else "") + f"错误：{s['error']}".replace("|", "\\|")
        lines.append(
            f"| {idx} | {s['sample_type_label']} | {s['isbn13']} | {ai_title.replace('|', '\\|')} | {pub.replace('|', '\\|')} | "
            f"{sample_status(s)} | {verdict(s.get('correct_version'))} | {'是' if s.get('intervention_required') else '否'} | "
            f"{money(s.get('cost_estimate'))} | {s.get('duration_ms') if s.get('duration_ms') is not None else '—'} | {flags} | {note} |"
        )
    lines.append("")
    lines.append("> 符号说明：来源/封面/目录列依次为“源 / 封 / 目”；`-` 表示未取得。全部明细（含实物预期字段、来源、冲突等）见同目录 Excel：`" + xlsx_path.name + "`。")
    lines.append("")

    lines.append("## 五、真机与扫码环境")
    lines.append("")
    if session_rows:
        lines.append("| 设备标识 | User-Agent | 本批次扫码条数 |")
        lines.append("|---|---|---:|")
        for ua, device_id, cnt in session_rows:
            ua_s = (ua or "—（前端未上报）").replace("|", "\\|")
            lines.append(f"| {device_id or '—'} | {ua_s} | {cnt} |")
        if is_shelf:
            lines.append("")
            lines.append("> A01 模式通过“连续录入”完成，上表按目标层 A01 的连续录入扫码会话统计；前端当前未上报 User-Agent，手机型号/浏览器由测试成员补充。")
    else:
        lines.append("（暂无扫码会话记录；如通过手动输入录入，请人工补充设备信息。）")
    lines.append("")
    lines.append("真机测试补充（弱光/反光/曲面书脊/脏污/对焦等，由测试成员补充）：")
    lines.append("")
    lines.append("- 手机型号 / 浏览器：")
    lines.append("- 扫码体验与问题：")
    lines.append("- 是否使用手动输入及原因：")
    lines.append("")

    lines.append("## 六、口径与限制")
    lines.append("")
    if is_shelf:
        lines.append(
            f"- 验证范围（新口径）：{shelf_level} 全部入库书籍按层内 `shelf_order` 顺序验证，不按 7 类挑书、不重扫、不重排；"
            "样本为唯一 ISBN，同书多册只生成一个验证样本（报告同时给出实体册数）。"
            "不再要求 7 类各自达标或凑满 50 本；样本量为实际唯一书目数（本轮预计 36–50 本），"
            "属于单层真实入库样本，非原设计 7 类分层抽样，结论外推时需注意样本量与结构限制。"
        )
        lines.append(
            "- 实体册与顺序：A01 实体册由连续录入按扫码顺序追加；验证清单只读该层入库记录生成，不改变实体册与架位顺序；"
            "删除/移除验证样本只移出验证清单，不删除 A01 实体册、书目、查询任务与用量记录。"
        )
    lines.append("- 版本正确：AI 返回书目与实物为同一版本（ISBN、版次、书名、作者、出版社、出版日期一致）；由工作室成员对照实物判断。")
    lines.append("- 自动入库的错误版本：AI 自动写入了书目事实且核对为版本错误。若 AI 标记待核对/未匹配而未自动填事实，不计入“自动写入”，但仍计入版本错误与人工干预。")
    lines.append("- 人工干预：默认按查询完成时信息状态判断——待核对/待补充/未匹配/查询失败 → 需干预；已完善 → 不需干预。正常逐本核对本身不计为干预；成员核对后可按“是否实际做了额外处理”在弹层覆盖开关（以最终记录为准）；人工编辑书目资料会自动标记为需干预。")
    lines.append("- 平均费用：样本关联查询的 Search API 成功请求费（两段检索：ISBN + ISBN版次，最多 2×¥0.005）+ 模型 Token 估算（含重试）÷ 已录入样本数；按调用时北京时间峰谷价与当时价格快照计算，实际以 DeepSeek 账单为准。")
    lines.append("- 检索与冲突口径：每次查询使用两段 DeepSeek Search API 检索并过滤噪声源，最多采用 8 条真实来源；模型只输出 source_index，服务端映射并校验。真正不同的书名/作者/出版社/出版年份/版次/ISBN/套装分册冲突 → 待核对且冲突字段不自动写入；装帧、页数、定价、同一年内月份差异及书名丛书前缀/作者占位或子集等描述性差异按来源优先级取信并留痕（resolved_differences），不阻断“已完善”。版次仅在来源明确写出时填写，印次不算版次；缺少版次仍为“待补充”，不推断。P0 前 5 本真实 ISBN 校准与假冲突处理见 `docs/P0-校准记录.md`。")
    lines.append("- 封面/目录获取率只作观察项；封面失败回退文字封面，不影响书目状态；P0 正式验收四项指标以设计方案 6.9 为准。")
    lines.append("- 本报告由系统按数据库记录生成；人工核对结论以成员在 P0 页面/Excel 中的记录为准。")
    lines.append("")
    lines.append("## 七、采购结论")
    lines.append("")
    if conclusion["status"] == "pass":
        target_label = f"{shelf_level} 入库验证" if is_shelf else "P0"
        lines.append(f"**不需要单独购买 ISBN 接口。** DeepSeek 检索 + 服务端来源核验 + 人工复核达到{target_label}验收指标，继续使用当前方案；后续全量建库保留来源校验与人工复核，并持续记录费用。")
    elif conclusion["status"] == "fail":
        lines.append("**暂不采购 ISBN 接口。** 先按未达标项优化提示词、来源核验与人工确认流程并复测；若复测仍不达标，再评估备用 ISBN 接口（可先使用免费测试额度）。")
    else:
        if is_shelf:
            lines.append(f"**尚未形成采购结论。** 请完成 {shelf_level} 全部入库样本核对后重新生成报告。")
        else:
            lines.append("**尚未形成采购结论。** 请完成 7 类共 50 本样本核对后重新生成报告。")
    lines.append("")
    lines.append("---")
    lines.append(f"*生成脚本：`app/scripts/generate_p0_report.py`；报告文件：`{out_path}`；Excel：`{xlsx_path}`。*")
    lines.append("")

    out_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"report written: {out_path}")
    print(f"xlsx written:   {xlsx_path}")
    print(f"status: {conclusion['status']} / isbn_api: {conclusion['isbn_api']} / verified: {counts['verified']}/{target_total}")


if __name__ == "__main__":
    main()
