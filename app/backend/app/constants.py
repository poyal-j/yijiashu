"""共享常量：状态、分类、P0 样本类型、价格快照等。"""
from __future__ import annotations

import os

APP_VERSION = "1.1.0"

# ---- 书目信息状态（与设计方案 4.5 对应）----
INFO_QUERYING = "querying"
INFO_COMPLETE = "complete"
INFO_NEEDS_REVIEW = "needs_review"
INFO_PENDING = "pending_info"
INFO_NOT_FOUND = "not_found"
INFO_STATUSES = [
    INFO_QUERYING,
    INFO_COMPLETE,
    INFO_NEEDS_REVIEW,
    INFO_PENDING,
    INFO_NOT_FOUND,
]
INFO_STATUS_LABELS = {
    INFO_QUERYING: "查询中",
    INFO_COMPLETE: "已完善",
    INFO_NEEDS_REVIEW: "待核对",
    INFO_PENDING: "待补充",
    INFO_NOT_FOUND: "未匹配",
}

# 判断“已完善”所需的核心字段（ISBN 永远来自输入，不来自 AI）
CORE_FIELDS = [
    "title",
    "authors",
    "publisher",
    "publish_date",
    "edition_statement",
]

# 必须提供真实来源的关键事实字段
KEY_FACT_FIELDS = ["title", "authors", "publisher"]

# 所有可展示/缺项计算的字段（按 JSON 结构顺序）
BOOK_FIELDS = [
    "title",
    "subtitle",
    "original_title",
    "edition_statement",
    "authors",
    "publisher",
    "publish_date",
    "binding",
    "pages",
    "price",
    "language",
    "set_name",
    "volume_label",
    "volume_index",
    "volume_total",
    "cover_url",
    "description",
    "author_bio",
    "toc",
]
EDITABLE_EDITION_FIELDS = [
    "title",
    "subtitle",
    "original_title",
    "edition_statement",
    "authors",
    "publisher",
    "publish_date",
    "binding",
    "pages",
    "price",
    "language",
    "set_name",
    "volume_label",
    "volume_index",
    "volume_total",
    "description",
    "author_bio",
    "toc",
    "category_l1",
    "category_l2",
    "tags",
]

# ---- 实体册状态（设计方案 4.2）----
COPY_ON_SHELF = "on_shelf"
COPY_SOLD = "sold"
COPY_UNCOLLECTED = "uncollected"
# V1.2 整理任务：暂不上架（待定位）——馆藏仍保留，但不在任何层；可在书籍详情重新上架
COPY_PENDING_LOCATION = "pending_location"
COPY_STATUSES = [COPY_ON_SHELF, COPY_SOLD, COPY_UNCOLLECTED, COPY_PENDING_LOCATION]
COPY_STATUS_LABELS = {
    COPY_ON_SHELF: "在书架",
    COPY_SOLD: "已卖出",
    COPY_UNCOLLECTED: "未收藏",
    COPY_PENDING_LOCATION: "暂不上架（待定位）",
}

# ---- 电子版状态（设计方案 5.6）----
EBOOK_STATUSES = ["have", "missing", "wanted", "other_edition", "not_needed"]
EBOOK_STATUS_LABELS = {
    "have": "已有电子版",
    "missing": "暂无电子版",
    "wanted": "待补充",
    "other_edition": "已有其他版本",
    "not_needed": "无需补充",
}

# ---- 异步任务状态 ----
JOB_QUEUED = "queued"
JOB_RUNNING = "running"
JOB_SUCCEEDED = "succeeded"
JOB_NEEDS_REVIEW = "needs_review"
JOB_FAILED = "failed"
JOB_CANCELED = "canceled"
JOB_STATUSES = [JOB_QUEUED, JOB_RUNNING, JOB_SUCCEEDED, JOB_NEEDS_REVIEW, JOB_FAILED, JOB_CANCELED]

JOB_TYPE_LOOKUP = "lookup"
JOB_TARGET_EDITION = "edition"

# ---- 扫码会话 / 记录 ----
SCAN_MODE_CONTINUOUS = "continuous"
SCAN_MODE_ADD = "add"
SCAN_MODE_P0 = "p0"
SCAN_MODES = [SCAN_MODE_CONTINUOUS, SCAN_MODE_ADD, SCAN_MODE_P0]

SCAN_CREATED = "created"
SCAN_DUPLICATE = "duplicate"

# ---- 来源类型（设计方案 6.3 来源优先级）----
SOURCE_PUBLISHER = "publisher_official"
SOURCE_LIBRARY = "library_catalog"
SOURCE_BIBLIO = "authoritative_bibliography"
SOURCE_BOOKSELLER = "bookseller"
SOURCE_OTHER = "other_public"
SOURCE_TYPE_LABELS = {
    SOURCE_PUBLISHER: "出版社官网",
    SOURCE_LIBRARY: "图书馆/权威书目",
    SOURCE_BIBLIO: "出版机构/权威书目数据库",
    SOURCE_BOOKSELLER: "正规图书销售平台",
    SOURCE_OTHER: "其他公开资料",
}

# ---- 分类体系（设计方案 6.6，初始化种子）----
TAXONOMY: list[tuple[str, list[str]]] = [
    ("基础医学", ["解剖学", "生理学", "病理学", "生物化学", "免疫学"]),
    ("临床医学", ["内科学", "外科学", "皮肤病学", "诊断学", "影像学"]),
    ("中医药学", ["中医基础", "中药学", "方剂学", "针灸"]),
    ("药学", ["药理学", "药剂学", "药品管理"]),
    ("康复与运动医学", ["运动解剖", "运动生理", "康复治疗", "姿态评估"]),
    ("医学科研", ["医学统计", "流行病学", "文献检索", "研究方法"]),
    ("医院管理", ["医院运营", "医疗质量", "等级评审", "绩效管理"]),
    ("医疗政策与经济", ["医保支付", "DRG", "DIP", "医疗改革", "卫生经济"]),
    ("医疗信息化", ["数据治理", "医院信息系统", "数字化转型"]),
    ("企业管理", ["战略管理", "组织管理", "运营管理", "流程管理"]),
    ("人力资源", ["招聘", "绩效", "培训", "人才发展"]),
    ("领导力", ["决策", "沟通", "团队建设", "管理思维"]),
    ("工具与方法", ["项目管理", "精益管理", "问题分析", "思维模型"]),
    ("其他", ["历史", "人文", "心理", "综合类"]),
]
SEED_TAGS = ["医院评审", "数据治理", "医疗质量", "绩效考核", "医保支付"]

# ---- P0 验证（设计方案 6.9）----
P0_SAMPLE_TYPES: list[dict] = [
    {"key": "general_management", "label": "普通管理类图书", "target": 10},
    {"key": "medical_textbook", "label": "医学教材", "target": 10},
    {"key": "hospital_management", "label": "医院管理专业图书", "target": 10},
    {"key": "old_edition", "label": "出版年代较早的图书", "target": 5},
    {"key": "same_title_editions", "label": "不同版次的同名书籍", "target": 5},
    {"key": "sets_volumes", "label": "套装及分册", "target": 5},
    {"key": "rare_specialist", "label": "相对冷门的专业书", "target": 5},
]
P0_SAMPLE_TYPE_KEYS = [x["key"] for x in P0_SAMPLE_TYPES]
P0_SAMPLE_TYPE_MAP = {x["key"]: x for x in P0_SAMPLE_TYPES}
P0_TARGET_TOTAL = sum(x["target"] for x in P0_SAMPLE_TYPES)  # 50

# P0 批次模式：
# - category：原设计 7 类分层抽样（50 本）；
# - shelf：按架层真实入库顺序验证（样本=该层全部唯一 ISBN，不预设 50，不分类）。
# shelf 模式不新增数据库列：批次 note 以 "shelf_level=A01" 约定标识（P0Batch.note 为 Text）。
P0_MODE_CATEGORY = "category"
P0_MODE_SHELF = "shelf"
P0_SHELF_NOTE_PREFIX = "shelf_level="
P0_SHELF_SAMPLE_PREFIX = "shelf_"

P0_ACCEPTANCE = {
    "correct_version_rate": 0.95,
    "wrong_auto_accepted_count": 0,
    "intervention_rate": 0.10,
    "avg_cost_cny": 0.10,
}

# ---- AI 价格与预算 ----
# 2026-12-16 核对；2026-12-17 复核官方定价页（DeepSeek V4.1 Flash）：
# 高峰时段（北京时间工作日 9:00-12:00、14:00-18:00，不含法定节假日）：
#   输入（缓存未命中）2 元/百万，输入（缓存命中）0.04 元/百万，输出 8 元/百万；
# 空闲时段为其一半；服务端联网工具不另收工具费。
# Search API：5 元/千次成功请求（0.005 元/次）。
PRICING_2026_12 = {
    "currency": "CNY",
    "model": "deepseek-flash",
    "peak": {
        "input_cache_miss_per_m": 2.0,
        "input_cache_hit_per_m": 0.04,
        "output_per_m": 8.0,
        "search_per_request": 0.005,
        "fetch_per_request": 0.005,
    },
    "off_peak": {
        "input_cache_miss_per_m": 1.0,
        "input_cache_hit_per_m": 0.02,
        "output_per_m": 4.0,
        "search_per_request": 0.005,
        "fetch_per_request": 0.005,
    },
    "note": "DeepSeek Flash 按北京时间区分高峰/空闲；Search/Fetch API 按成功请求计费；服务端联网工具不单独计费。实际以服务商账单为准。",
}

BUDGET_BUCKET_FIRST_BUILD = "first_build"
BUDGET_BUCKET_MONTHLY = "monthly"

# ---- V1.1 发现 / 月度调研 ----
PURPOSE_MONTHLY_RESEARCH = "monthly_research"
RESEARCH_REPORT_RUNNING = "running"
RESEARCH_REPORT_SUCCEEDED = "succeeded"
RESEARCH_REPORT_EMPTY = "empty"
RESEARCH_REPORT_FAILED = "failed"
RESEARCH_TRIGGER_MANUAL = "manual"
RESEARCH_TRIGGER_AUTO = "auto"
RECOMMENDATION_ACTIVE = "active"
RECOMMENDATION_WANTED = "wanted"
RECOMMENDATION_IGNORED = "ignored"
WISHLIST_WANTED = "wanted"
WISHLIST_PURCHASED = "purchased"
KEY_CANDIDATE_PENDING = "pending"
KEY_CANDIDATE_KEYED = "keyed"
KEY_CANDIDATE_DISMISSED = "dismissed"

RESEARCH_TYPE_LABELS: dict[str, str] = {
    "new_edition": "新版 / 修订版",
    "author_new_work": "作者新作",
    "subject_new_book": "主题新书",
    "series_new_volume": "丛书 / 套装补全",
    "ebook_available": "正版电子版线索",
}
RESEARCH_TYPE_ORDER: list[str] = [
    "new_edition",
    "author_new_work",
    "subject_new_book",
    "series_new_volume",
    "ebook_available",
]

# ---- 其他 ----
DEFAULT_LANGUAGE = "zh-CN"
DEFAULT_EBOOK_STATUS = "missing"
DEFAULT_TIMEZONE = "Asia/Shanghai"
# 允许测试实例通过环境变量换 cookie 名，与主实例（同主机不同端口）隔离登录态；默认不改。
SESSION_COOKIE_NAME = os.getenv("SESSION_COOKIE_NAME", "yj_session").strip() or "yj_session"
CSRF_HEADER = "X-Yijiashu-Request"
CSRF_HEADER_VALUE = "1"
