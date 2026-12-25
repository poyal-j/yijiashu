"""操作记录查询：按书目 / 全局查询审计日志（操作人、时间、动作、摘要）。

契约见 app/docs/V1.0-补齐-接口与页面契约.md 第 5 节：
- 全局 ``GET /api/history``：排除 ``auth.*``；支持 ``before_id`` 游标、``action`` 精确/多值/通配/类别；
- 书目 ``GET /api/editions/{id}/history``：收录该书目、其全部复本（含已卖出）、电子书相关审计，
  以及 after_json/before_json 中含 ``edition_id`` 的审计（如 scan.undo、copy.*、ebook.*）。
- ``action_label`` 全量中文映射；``actor_name`` 取 ``User.display_name``，无操作人显示“系统”。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from ..constants import COPY_SOLD, EBOOK_STATUS_LABELS
from ..errors import not_found
from ..models import AuditLog, Copy, EbookFile, Edition, User

DEFAULT_LIMIT = 100
MAX_LIMIT = 500

# 已知动作的中文标签
ACTION_LABELS: dict[str, str] = {
    # 扫码 / 复本
    "scan.create": "扫码入库",
    "scan.duplicate": "扫码查重",
    "scan.p0": "P0 验证扫码",
    "scan.p0.duplicate": "P0 验证扫码（重复）",
    "scan.undo": "撤销上一条扫码",
    "scan.session.create": "开始扫码",
    "scan.session.finish": "结束扫码",
    "copy.add": "新增复本",
    # 复本操作
    "copy.move": "移动位置",
    "copy.reorder": "调整层内顺序",
    "copy.sell": "标记已卖出",
    "copy.reshelve": "重新上架",
    "copy.edit": "修改分册标签",
    # 书目编辑 / 资料
    "edition.edit": "编辑资料",
    "edition.manual_create": "手动入库（无 ISBN）",
    "edition.delete": "彻底删除书籍",
    "edition.volume_create": "新增分册书目",
    "edition.split_volume": "拆分复本为分册",
    "edition.key": "切换重点标记",
    "edition.refresh": "重新获取资料",
    "edition.cover.upload": "上传封面",
    "edition.cover.remove": "移除封面",
    "edition.import": "批量导入书目",
    # 书架 / 层
    "shelf.create": "新增书架",
    "shelf.update": "修改书架",
    "shelf.delete": "删除书架",
    "level.create": "新增架层",
    "level.delete": "删除架层",
    "level.photo.upload": "上传层位照片",
    "level.photo.delete": "移除层位照片",
    # 电子书
    "ebook.upload": "上传电子书",
    "ebook.delete": "删除电子书",
    "ebook.status": "设置电子版状态",
    # 导入 / 备份
    "import.commit": "批量导入",
    "backup.create": "创建备份",
    "backup.auto": "自动备份",
    "backup.restore_drill": "恢复演练",
    # 发现 / 月报 / 想买（V1.1）
    "discover.report.generate": "生成月度调研",
    "discover.recommendation.feedback": "推荐反馈（想买/忽略）",
    "discover.wishlist.add": "加入想买清单",
    "discover.wishlist.update": "更新想买清单",
    "discover.wishlist.delete": "移除想买清单",
    "discover.wishlist.convert": "想买转馆藏",
    "discover.key_candidate.decide": "处理重点候选",
    "discover.report.notify": "自动月报失败邮件通知",
    # 书架拍照整理（V1.2）
    "shelf.rearrange.create": "开始整理书架",
    "shelf.rearrange.photo.add": "上传整理照片",
    "shelf.rearrange.photo.update": "调整整理照片",
    "shelf.rearrange.photo.delete": "删除整理照片",
    "shelf.rearrange.recognize": "识别整理照片",
    "shelf.rearrange.level.rebuild": "重新合并层位识别",
    "shelf.rearrange.slot.update": "调整整理槽位",
    "shelf.rearrange.missing.resolve": "处理未找到书籍",
    "shelf.rearrange.apply": "应用书架整理",
    "shelf.rearrange.undo": "撤销书架整理",
    "shelf.rearrange.cancel": "取消整理任务",
    # 其他
    "settings.update": "修改系统设置",
    "settings.ai.update": "修改 AI 服务设置",
    "settings.notify.test": "测试邮件通知",
    "member.create": "新增成员",
    "member.update": "修改成员信息",
    "p0.batch.create": "创建 P0 批次",
    "p0.shelf_batch.create": "创建 P0 入库验证批次",
    "p0.shelf_batch.sync": "同步 P0 入库验证批次",
    "p0.sample.create": "新增 P0 样本",
    "p0.sample.verify": "核对 P0 样本",
    "p0.sample.delete": "删除 P0 样本",
    "auth.login": "登录",
    "auth.logout": "退出登录",
    "auth.change_password": "修改密码",
}

# 类别键 → 精确动作 / 前缀（Lead 约定；scan 额外含 copy.add，入库=扫码+复本）
_CATEGORY_EXACT: dict[str, list[str]] = {
    "scan": ["scan.create", "scan.duplicate", "scan.p0", "scan.p0.duplicate", "scan.undo", "copy.add"],
    "move": ["copy.move"],
    "sell": ["copy.sell"],
    "reshelve": ["copy.reshelve"],
    "reorder": ["copy.reorder"],
    "edit": [
        "edition.edit",
        "edition.manual_create",
        "edition.key",
        "edition.refresh",
        "copy.edit",
    ],
    "import": ["import.commit", "edition.import"],
    "delete": ["edition.delete"],
    "volume": ["edition.volume_create", "edition.split_volume"],
    "discover": [
        "discover.report.generate",
        "discover.recommendation.feedback",
        "discover.wishlist.add",
        "discover.wishlist.update",
        "discover.wishlist.delete",
        "discover.wishlist.convert",
        "discover.key_candidate.decide",
        "discover.report.notify",
    ],
}
_CATEGORY_PREFIX: dict[str, list[str]] = {
    "edit": ["edition.cover."],
    "ebook": ["ebook."],
    "import": ["import."],
    "shelf": ["shelf.", "level."],
    "backup": ["backup."],
}
_CATEGORY_ALIASES: dict[str, str] = {
    "scan": "scan",
    "inbound": "scan",
    "入库": "scan",
    "move": "move",
    "移动": "move",
    "sell": "sell",
    "卖出": "sell",
    "reshelve": "reshelve",
    "上架": "reshelve",
    "reorder": "reorder",
    "排序": "reorder",
    "edit": "edit",
    "编辑": "edit",
    "ebook": "ebook",
    "电子书": "ebook",
    "import": "import",
    "导入": "import",
    "shelf": "shelf",
    "level": "shelf",
    "书架": "shelf",
    "架层": "shelf",
    "backup": "backup",
    "备份": "backup",
    "delete": "delete",
    "删除": "delete",
    "volume": "volume",
    "分册": "volume",
    "拆分": "volume",
    "discover": "discover",
    "发现": "discover",
    "月报": "discover",
    "other": "other",
    "其他": "other",
}
_ALL_TOKENS = {"", "all", "全部", "*"}


# ---------------------------------------------------------------------------
# 标签 / 类别解析
# ---------------------------------------------------------------------------
def action_label(action: str) -> str:
    action = str(action or "")
    if action in ACTION_LABELS:
        return ACTION_LABELS[action]
    prefix = action.split(".", 1)[0]
    fallback = {
        "scan": "扫码操作",
        "copy": "复本操作",
        "edition": "书目操作",
        "shelf": "书架管理",
        "level": "架层管理",
        "ebook": "电子书操作",
        "import": "批量导入",
        "backup": "备份",
        "p0": "P0 验证",
        "settings": "系统设置",
        "member": "成员管理",
        "auth": "账号操作",
    }.get(prefix)
    return fallback or action or "其他操作"


def _category_matches(action: str, category: str) -> bool:
    if category == "other":
        return not _in_any_category(action)
    if action in _CATEGORY_EXACT.get(category, []):
        return True
    return any(action.startswith(pref) for pref in _CATEGORY_PREFIX.get(category, []))


def _in_any_category(action: str) -> bool:
    for cat in set(_CATEGORY_EXACT) | set(_CATEGORY_PREFIX):
        if _category_matches(action, cat):
            return True
    return False


def _parse_action_tokens(raw: str | None) -> list[tuple[str, str]] | None:
    """把 action 参数解析为 token 列表：[("exact", action)|("prefix", prefix)|("other", "")]。

    返回 None 表示不过滤（未传 / all / 全部）。
    """
    text = str(raw or "").strip()
    if text.lower() in _ALL_TOKENS:
        return None
    tokens: list[tuple[str, str]] = []
    saw_any = False
    for part in text.replace("，", ",").split(","):
        token = part.strip()
        if not token:
            continue
        low = token.lower()
        if low in _ALL_TOKENS:
            return None
        if token in _CATEGORY_ALIASES:
            cat = _CATEGORY_ALIASES[token]
            saw_any = True
            if cat == "other":
                tokens.append(("other", ""))
                continue
            for code in _CATEGORY_EXACT.get(cat, []):
                tokens.append(("exact", code))
            for pref in _CATEGORY_PREFIX.get(cat, []):
                tokens.append(("prefix", pref))
            continue
        saw_any = True
        if token.endswith("*"):
            tokens.append(("prefix", token[:-1]))
        else:
            tokens.append(("exact", token))
    if not saw_any:
        return None
    # 去重保序
    seen: set[tuple[str, str]] = set()
    uniq: list[tuple[str, str]] = []
    for t in tokens:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq


def _action_matches(action: str, tokens: list[tuple[str, str]]) -> bool:
    for kind, val in tokens:
        if kind == "exact" and action == val:
            return True
        if kind == "prefix" and action.startswith(val):
            return True
        if kind == "other" and not _in_any_category(action):
            return True
    return False


def _tokens_sql_conditions(tokens: list[tuple[str, str]]):
    conds = []
    for kind, val in tokens:
        if kind == "exact":
            conds.append(AuditLog.action == val)
        elif kind == "prefix":
            conds.append(AuditLog.action.like(f"{val}%"))
    return conds


# ---------------------------------------------------------------------------
# 摘要构建
# ---------------------------------------------------------------------------
def _d(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _first(after: dict, before: dict, *keys: str) -> Any:
    for src in (after, before):
        for k in keys:
            v = src.get(k)
            if v not in (None, "", [], {}):
                return v
    return None


def _book_prefix(title: str | None) -> str:
    return f"《{title}》" if title else ""


def _short_list(items: Any, limit: int = 8) -> str:
    if not isinstance(items, (list, tuple)):
        return ""
    vals = [str(x) for x in items if x not in (None, "")]
    if len(vals) > limit:
        return "、".join(vals[:limit]) + f" 等 {len(vals)} 项"
    return "、".join(vals)


def build_summary(
    action: str,
    *,
    after: Any = None,
    before: Any = None,
    title: str | None = None,
) -> str:
    """根据动作与审计快照生成中文摘要（尽量包含书目、位置、状态等关键信息）。"""
    a = _d(after)
    b = _d(before)
    t = title or _first(a, b, "title", "edition_title", "book_title")
    book = _book_prefix(t)
    label = action_label(action)

    if action == "scan.create":
        level = _first(a, b, "target_level_code", "shelf_level_code")
        order = _first(a, b, "shelf_order", "order")
        extra = f"（第 {order} 位）" if order is not None else ""
        return f"{book}扫码入库到 {level or '—'}{extra}"
    if action == "scan.duplicate":
        level = _first(a, b, "target_level_code")
        return f"{book}扫码发现书目已在库（目标层 {level or '—'}），未重复创建"
    if action in ("scan.p0", "scan.p0.duplicate"):
        kind = _first(a, b, "sample_type")
        tail = "（重复）" if action.endswith("duplicate") else ""
        return f"P0 验证扫码{tail}：{book or _first(a, b, 'isbn13') or '样本'}{f'（{kind}）' if kind else ''}"
    if action == "scan.undo":
        return f"撤销上一条扫码记录{('：' + book) if book else ''}"
    if action == "scan.session.create":
        return f"开始扫码（目标层 {_first(a, b, 'target_level_code') or '—'}，模式 {_first(a, b, 'mode') or '—'}）"
    if action == "scan.session.finish":
        return f"结束扫码（目标层 {_first(a, b, 'target_level_code') or '—'}）"
    if action == "copy.add":
        level = _first(a, b, "shelf_level_code", "target_level_code")
        order = _first(a, b, "shelf_order")
        return f"{book}新增复本到 {level or '—'}{f'（第 {order} 位）' if order is not None else ''}"
    if action == "copy.move":
        from_level = _first(a, b, "from_level", "shelf_level_code")
        to_level = _first(a, b, "to_level")
        order = _first(a, b, "order", "shelf_order")
        return f"{book}从 {from_level or '—'} 移到 {to_level or '—'}{f'（第 {order} 位）' if order is not None else ''}"
    if action == "copy.reorder":
        direction = "上移" if _first(a, b, "direction") == "up" else "下移"
        level = _first(a, b, "shelf_level_code")
        frm = _first(a, b, "from_order")
        to = _first(a, b, "to_order", "order", "shelf_order")
        return f"{book}调整层内顺序（{level or '—'}）：{direction}，第 {frm if frm is not None else '—'} 位 → 第 {to if to is not None else '—'} 位"
    if action == "copy.sell":
        loc = _first(a, b, "last_location_code")
        note = _first(a, b, "note", "sold_note")
        return f"{book}标记已卖出（原位置 {loc or '—'}{f'；备注：{note}' if note else ''}）"
    if action == "copy.reshelve":
        to_level = _first(a, b, "to_level", "shelf_level_code")
        order = _first(a, b, "order", "shelf_order")
        return f"{book}重新上架到 {to_level or '—'}{f'（第 {order} 位）' if order is not None else ''}"
    if action == "copy.edit":
        old = b.get("volume_label")
        new = a.get("volume_label")
        if new is None and old is None:
            return f"{book}修改分册标签：未设置"
        if new is None:
            return f"{book}清空分册标签（原：{old}）"
        if old is None:
            return f"{book}设置分册标签：{new}"
        return f"{book}修改分册标签：{old} → {new}"
    if action == "edition.edit":
        fields = _short_list(_first(a, b, "edited_fields"))
        return f"{book}编辑资料{f'：{fields}' if fields else ''}"
    if action == "edition.manual_create":
        level = _first(a, b, "shelf_level_code")
        order = _first(a, b, "shelf_order")
        return f"{book}手动入库（无 ISBN）到 {level or '—'}{f'（第 {order} 位）' if order is not None else ''}"
    if action == "edition.delete":
        copies = _first(a, b, "copies_deleted", "copies") or 0
        ebooks = _first(a, b, "ebooks_deleted", "ebooks") or 0
        return f"{book}彻底删除（实体册 {copies} 册、电子书 {ebooks} 个；不可恢复，操作审计保留）"
    if action in ("edition.volume_create", "edition.split_volume"):
        src = _first(a, b, "source_title") or t
        new_title = _first(a, b, "new_title", "title") or src
        src_book = _book_prefix(src)
        new_book = _book_prefix(new_title)
        vol = _first(a, b, "volume_label", "new_volume_label") or ""
        v_idx = _first(a, b, "volume_index", "new_volume_index")
        v_total = _first(a, b, "volume_total", "new_volume_total")
        vol_tail = f"（{vol}{f' {v_idx}/{v_total}' if v_idx is not None and v_total is not None else ''}）" if vol else ""
        if action == "edition.split_volume":
            return f"{src_book}拆分复本为分册{new_book}{vol_tail}"
        return f"{src_book}新增分册{new_book}{vol_tail}"
    if action == "edition.key":
        flag = a.get("key_flag", b.get("key_flag"))
        return f"{book}{'标记为重点' if flag else '取消重点标记'}"
    if action == "edition.refresh":
        job_id = _first(a, b, "job_id")
        return f"{book}重新获取资料{f'（任务 #{job_id}）' if job_id is not None else ''}"
    if action == "edition.cover.upload":
        return f"{book}上传封面"
    if action == "edition.cover.remove":
        return f"{book}移除封面"
    if action == "edition.import":
        act_raw = _first(a, b, "action")
        act_cn = {
            "created": "新建书目",
            "appended_copies": "追加复本",
            "manual_created": "手动入库",
        }.get(str(act_raw), str(act_raw) if act_raw else "")
        row = _first(a, b, "row")
        return f"{book}批量导入{f'：{act_cn}' if act_cn else ''}{f'（第 {row} 行）' if row is not None else ''}"
    if action == "shelf.create":
        code = _first(a, b, "code")
        name = _first(a, b, "name")
        levels = a.get("levels")
        return f"新增书架 {code or '—'}（{name or '—'}，{len(levels) if isinstance(levels, list) else '—'} 层）"
    if action == "shelf.update":
        code = _first(a, b, "code")
        old = b.get("name")
        new = a.get("name")
        return f"书架 {code or '—'} 改名：{old or '—'} → {new or '—'}"
    if action == "shelf.delete":
        code = _first(a, b, "code")
        name = _first(a, b, "name")
        deleted = a.get("deleted_levels") or []
        return f"删除书架 {code or '—'}（{name or '—'}）{f'，含 {len(deleted)} 层' if deleted else ''}"
    if action == "level.create":
        return f"书架 {_first(a, b, 'shelf_code') or '—'} 新增层 {_first(a, b, 'code') or '—'}"
    if action == "level.delete":
        shelf_code = _first(a, b, "shelf_code") or "—"
        code = _first(a, b, "code") or "—"
        renum = a.get("renumbered") or []
        extra = f"，后续 {len(renum)} 层重编号、{a.get('updated_copies', 0)} 册同步" if renum else ""
        return f"书架 {shelf_code} 删除层 {code}{extra}"
    if action == "ebook.upload":
        filename = _first(a, b, "filename")
        fmt = _first(a, b, "format")
        return f"{book}上传电子书：{filename or '文件'}{f'（{str(fmt).upper()}）' if fmt else ''}"
    if action == "ebook.delete":
        filename = _first(a, b, "filename")
        return f"{book}删除电子书：{filename or '文件'}"
    if action == "ebook.status":
        status = _first(a, b, "ebook_status", "status")
        return f"{book}电子版状态改为“{EBOOK_STATUS_LABELS.get(str(status), str(status or '—'))}”"
    if action == "import.commit":
        summary = _d(a.get("summary") or b.get("summary"))
        success = summary.get("success_rows", _first(a, b, "success_rows", "success", "imported_rows"))
        errors = summary.get("error_count", _first(a, b, "error_count", "errors"))
        fname = _first(a, b, "filename")
        parts = []
        if success is not None:
            parts.append(f"成功 {success} 行")
        if errors is not None:
            parts.append(f"错误 {errors} 行")
        extra = f"（{'，'.join(parts)}）" if parts else ""
        return f"批量导入{extra}{f'：{fname}' if fname else ''}"
    if action.startswith("backup."):
        filename = _first(a, b, "filename")
        kind = _first(a, b, "kind")
        kind_cn = {"auto": "自动", "manual": "手动"}.get(str(kind), "")
        return f"{label}{f'（{kind_cn}）' if kind_cn else ''}{f'：{filename}' if filename else ''}"
    if action == "settings.update" or action.startswith("settings."):
        keys = _first(a, b, "keys", "changed_keys")
        if not keys and (a or b):
            keys = [k for k in list(a.keys()) + list(b.keys()) if k not in ("keys",) and a.get(k) != b.get(k)]
        return f"{label}{f'：{_short_list(keys)}' if keys else ''}"
    if action == "member.create":
        username = _first(a, b, "username")
        name = _first(a, b, "display_name", "name")
        return f"新增成员 {username or '—'}{f'（{name}）' if name else ''}"
    if action == "member.update":
        old_name, new_name = b.get("display_name"), a.get("display_name")
        bits = []
        if old_name != new_name and (old_name or new_name):
            bits.append(f"姓名：{old_name or '—'} → {new_name or '—'}")
        if "active" in a and a.get("active") != b.get("active"):
            bits.append("启用" if a.get("active") else "停用")
        return f"修改成员信息{f'：{"，".join(bits)}' if bits else ''}"
    if action == "p0.batch.create":
        return f"创建 P0 批次：{_first(a, b, 'name') or '—'}"
    if action == "p0.shelf_batch.create":
        level = _first(a, b, "level", "shelf_level_code")
        return f"创建 P0 入库验证批次：{_first(a, b, 'name') or '—'}{f'（{level}）' if level else ''}"
    if action == "p0.shelf_batch.sync":
        level = _first(a, b, "level")
        return (
            f"同步 P0 入库验证批次{f'（{level}）' if level else ''}："
            f"{a.get('copies', 0)} 册 / {a.get('unique_editions', 0)} 书目，"
            f"新增 {a.get('new_samples', 0)} 样本"
        )
    if action in ("p0.sample.create", "p0.sample.verify", "p0.sample.delete"):
        isbn = _first(a, b, "isbn13")
        batch_id = _first(a, b, "batch_id")
        base = f"{label}：{isbn or '—'}{f'（批次 #{batch_id}）' if batch_id is not None else ''}"
        if action == "p0.sample.verify" and a.get("correct_version") is not None:
            base += "，版本正确" if a.get("correct_version") else "，版本有误"
        return base
    # 兜底：动作标签 + 书目 + 少量关键信息
    bits = []
    for key, cn in (
        ("filename", "文件"),
        ("name", "名称"),
        ("code", "编号"),
        ("isbn13", "ISBN"),
        ("note", "备注"),
    ):
        val = _first(a, b, key)
        if val not in (None, ""):
            bits.append(f"{cn} {val}")
            break
    return f"{label}{('：' + book) if book else ''}{('（' + '，'.join(bits) + '）') if bits else ''}"


# ---------------------------------------------------------------------------
# 读取辅助
# ---------------------------------------------------------------------------
def _actor_names(db: Session, rows: list[AuditLog]) -> dict[int, str]:
    ids = {int(r.actor_id) for r in rows if r.actor_id is not None}
    if not ids:
        return {}
    return {
        int(uid): (display_name or "未命名成员")
        for uid, display_name in db.execute(select(User.id, User.display_name).where(User.id.in_(ids))).all()
    }


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except Exception:
        return None


def _clamp_limit(limit: Any) -> int:
    try:
        value = int(limit)
    except Exception:
        value = DEFAULT_LIMIT
    return min(max(value, 1), MAX_LIMIT)


def _edition_id_from_audit(row: AuditLog, copy_map: dict[int, int], ebook_map: dict[int, int]) -> int | None:
    after = _d(row.after_json)
    before = _d(row.before_json)
    et, eid = row.entity_type, row.entity_id
    if et == "edition":
        return _int_or_none(eid)
    if et == "copy" and eid is not None and int(eid) in copy_map:
        return copy_map[int(eid)]
    if et == "ebook" and eid is not None and int(eid) in ebook_map:
        return ebook_map[int(eid)]
    return _int_or_none(after.get("edition_id")) or _int_or_none(before.get("edition_id"))


def _snapshot_title(row: AuditLog) -> str | None:
    """审计快照中的书名（优先于当前书目标题，避免书目删除后 ID 复用造成误显示）。"""
    after = _d(row.after_json)
    before = _d(row.before_json)
    return _first(after, before, "title", "edition_title", "book_title")


def _audit_title(row: AuditLog, fallback: str | None = None) -> str | None:
    # 快照优先：即使书目已被彻底删除、ID 又被新书复用，旧记录仍显示当时的书名。
    return _snapshot_title(row) or fallback


def _row_in_edition_scope(row: AuditLog, edition_id: int, copy_ids: set[int], ebook_ids: set[int]) -> bool:
    # 彻底删除审计只属于已不存在的旧书目；即使 ID 被新书复用，也不能算进新书历史
    if row.action == "edition.delete":
        return False
    et, eid = row.entity_type, row.entity_id
    after = _d(row.after_json)
    before = _d(row.before_json)
    if et == "edition" and eid is not None and int(eid) == edition_id:
        return True
    if et == "copy" and eid is not None and int(eid) in copy_ids:
        return True
    if et == "ebook" and eid is not None and int(eid) in ebook_ids:
        return True
    if _int_or_none(after.get("edition_id")) == edition_id:
        return True
    if _int_or_none(before.get("edition_id")) == edition_id:
        return True
    # 分册新增/拆分：源书目通过 source_edition_id 关联（新分册本身由 entity_id 关联）
    if _int_or_none(after.get("source_edition_id")) == edition_id:
        return True
    if _int_or_none(before.get("source_edition_id")) == edition_id:
        return True
    return False


def _details(row: AuditLog) -> dict | None:
    before = row.before_json if isinstance(row.before_json, dict) and row.before_json else None
    after = row.after_json if isinstance(row.after_json, dict) and row.after_json else None
    if before is None and after is None:
        return None
    out: dict[str, Any] = {}
    if before is not None:
        out["before"] = before
    if after is not None:
        out["after"] = after
    return out


# ---------------------------------------------------------------------------
# 书目历史
# ---------------------------------------------------------------------------
def edition_history(db: Session, edition_id: int, limit: int = DEFAULT_LIMIT) -> dict:
    edition = db.get(Edition, edition_id)
    if edition is None or edition.deleted_at is not None:
        raise not_found("书目不存在")
    limit = _clamp_limit(limit)
    copy_ids = {int(x) for x in db.scalars(select(Copy.id).where(Copy.edition_id == edition_id)).all()}
    ebook_ids = {int(x) for x in db.scalars(select(EbookFile.id).where(EbookFile.edition_id == edition_id)).all()}

    scope = or_(
        and_(AuditLog.entity_type == "edition", AuditLog.entity_id == edition_id),
        AuditLog.entity_type.in_(["copy", "ebook", "scan_entry", "p0_sample"]),
        # 分册新增/拆分审计挂在“新分册”实体上，源书目通过 source_edition_id 关联；
        # 候选集需包含这些动作，再由 _row_in_edition_scope 做精确判断。
        AuditLog.action.in_(["edition.volume_create", "edition.split_volume"]),
    )
    candidates = list(
        db.scalars(
            select(AuditLog)
            .where(~AuditLog.action.like("auth.%"))
            .where(scope)
            # 彻底删除后 SQLite 可能复用最大 ID；按书目创建时间截断，避免把上一本的历史算到新书头上
            .where(AuditLog.created_at >= edition.created_at)
            .order_by(AuditLog.id.desc())
        ).all()
    )
    rows = [r for r in candidates if _row_in_edition_scope(r, edition_id, copy_ids, ebook_ids)]
    total = len(rows)
    page = rows[:limit]
    names = _actor_names(db, page)
    title = edition.title
    items = []
    for r in page:
        rid = int(r.actor_id) if r.actor_id is not None else None
        item: dict[str, Any] = {
            "id": r.id,
            "action": r.action,
            "action_label": action_label(r.action),
            "actor_id": rid,
            "actor_name": names.get(rid, "系统") if rid is not None else "系统",
            "created_at": r.created_at,
            "entity_type": r.entity_type,
            "entity_id": r.entity_id,
            "summary": build_summary(r.action, after=r.after_json, before=r.before_json, title=title),
        }
        details = _details(r)
        if details is not None:
            item["details"] = details
        items.append(item)
    return {"items": items, "total": total}


# ---------------------------------------------------------------------------
# 全局历史
# ---------------------------------------------------------------------------
def global_history(
    db: Session,
    *,
    limit: int = DEFAULT_LIMIT,
    before_id: int | None = None,
    action: str | None = None,
) -> dict:
    limit = _clamp_limit(limit)
    tokens = _parse_action_tokens(action)
    base = select(AuditLog).where(~AuditLog.action.like("auth.%"))
    if before_id is not None:
        base = base.where(AuditLog.id < int(before_id))

    if tokens is None:
        rows = list(db.scalars(base.order_by(AuditLog.id.desc()).limit(limit)).all())
    elif any(kind == "other" for kind, _ in tokens):
        # “其他”= 不属于任何已定义类别：取候选后 Python 过滤，保证语义准确
        candidates = list(db.scalars(base.order_by(AuditLog.id.desc())).all())
        matched = [r for r in candidates if _action_matches(r.action, tokens)]
        rows = matched[:limit]
    else:
        conds = _tokens_sql_conditions(tokens)
        q = base
        if conds:
            q = q.where(or_(*conds))
        rows = list(db.scalars(q.order_by(AuditLog.id.desc()).limit(limit)).all())

    names = _actor_names(db, rows)

    # 批量解析 copy/ebook → edition（用于已删除复本/电子书兜底）
    copy_entity_ids = {int(r.entity_id) for r in rows if r.entity_type == "copy" and r.entity_id is not None}
    ebook_entity_ids = {int(r.entity_id) for r in rows if r.entity_type == "ebook" and r.entity_id is not None}
    copy_map: dict[int, int] = {}
    if copy_entity_ids:
        copy_map = {
            int(cid): int(eid)
            for cid, eid in db.execute(select(Copy.id, Copy.edition_id).where(Copy.id.in_(copy_entity_ids))).all()
        }
    ebook_map: dict[int, int] = {}
    if ebook_entity_ids:
        ebook_map = {
            int(eid): int(edid)
            for eid, edid in db.execute(
                select(EbookFile.id, EbookFile.edition_id).where(EbookFile.id.in_(ebook_entity_ids))
            ).all()
        }

    resolved_ids: list[int | None] = [_edition_id_from_audit(r, copy_map, ebook_map) for r in rows]
    edition_ids = {eid for eid in resolved_ids if eid is not None}
    editions: dict[int, Edition] = {}
    if edition_ids:
        editions = {int(e.id): e for e in db.scalars(select(Edition).where(Edition.id.in_(edition_ids))).all()}

    items = []
    for r, eid in zip(rows, resolved_ids):
        rid = int(r.actor_id) if r.actor_id is not None else None
        ed = editions.get(eid) if eid is not None else None
        # 判断该审计是否属于当前这一“世代”的书目：删除后 ID 复用、或记录早于新书创建，均不关联
        same_incarnation = ed is not None and ed.deleted_at is None and r.created_at >= ed.created_at
        live_edition_id = (
            int(ed.id) if same_incarnation and r.action != "edition.delete" else None
        )
        snapshot_title = _snapshot_title(r)
        if same_incarnation and r.action != "edition.delete" and ed is not None:
            # 当前仍存在的书目：沿用当前书名（例如后来改过书名，旧记录也显示最新书名）
            title = ed.title or snapshot_title
        else:
            # 已删除书目/删除动作/ID 被复用：只用审计快照，避免张冠李戴
            title = snapshot_title
        items.append(
            {
                "id": r.id,
                "action": r.action,
                "action_label": action_label(r.action),
                "actor_name": names.get(rid, "系统") if rid is not None else "系统",
                "created_at": r.created_at,
                "edition_id": live_edition_id,
                "edition_title": title,
                "entity_type": r.entity_type,
                "entity_id": r.entity_id,
                "summary": build_summary(r.action, after=r.after_json, before=r.before_json, title=title),
            }
        )
    return {"items": items}
