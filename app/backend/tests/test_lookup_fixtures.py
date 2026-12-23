"""lookup 测试共享夹具与构造器（不依赖真实网络/真实 API）。

本文件命名为 test_lookup_fixtures.py 以便被 pytest 收集但无测试用例；
其它测试文件通过 `import test_lookup_fixtures as fx` 复用。
"""
from __future__ import annotations

import copy
import io
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import httpx
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import worker
from app.config import Settings
from app.constants import (
    BUDGET_BUCKET_FIRST_BUILD,
    JOB_QUEUED,
    JOB_TARGET_EDITION,
    JOB_TYPE_LOOKUP,
    SEED_TAGS,
    TAXONOMY,
)
from app.db import Base
from app.models import Category, Edition, Job, Setting, Tag
from app.services import pricing, source_validation as sv
from app.services.budget import SETTINGS_KEY, enqueue_lookup_job
from app.services.deepseek import DeepSeekClient

# 固定测试时间：2026-12-17 20:00 北京时间 = 12:00 UTC（空闲时段，便于确定性成本断言）
NOW = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)
ISBN = "9787117363310"
ISBN10 = "7117363310"

# 6000 输入 + 1000 输出（空闲价：输入 1 元/M，输出 4 元/M）→ 0.006 + 0.004 = 0.010 元
MODEL_USAGE: dict = {
    "prompt_tokens": 6000,
    "completion_tokens": 1000,
    "total_tokens": 7000,
    "prompt_tokens_details": {"cached_tokens": 0},
    "completion_tokens_details": {"reasoning_tokens": 0},
    "prompt_cache_hit_tokens": 0,
    "prompt_cache_miss_tokens": 6000,
}

SEARCH_PRICE = 0.005
MODEL_PRICE = 0.01

# ---------------------------------------------------------------------------
# 检索来源夹具（覆盖 cppinfo / pmphmall / aijiaocai / dangdang / thep / yuntaigo）
# ---------------------------------------------------------------------------
SOURCE_CPPINFO = {
    "title": "医学统计学(第8版)",
    "url": "http://book.cppinfo.cn/Encyclopedias/home/index?id=4724874#1",
    "site_name": "cppinfo.cn",
    "site_icon": "https://cdn.deepseek.com/site-icons/cppinfo.cn",
    "authority": 4,
    "rerank_score": 2.0066,
    "date": None,
    "summary": "书名： 医学统计学(第8版) 著者： 李康 贺佳 定价： ￥ 58.00 ISBN： 9787117363310",
    "snippet": "书名： 医学统计学(第8版) 著者： 李康 贺佳 定价： ￥ 58.00",
    "content": (
        "分享\n\n## 医学统计学(第8版)\n\n书名： 医学统计学(第8版)\n\n著者： 李康 贺佳\n\n"
        "编者：\n\n译者：\n\n定价： ￥ 58.00\n\n责任编辑： 暂无\n\n出版时间： 2024年05月\n\n"
        "ISBN： 9787117363310\n\n读者范围： 相关研究人员\n\n中图分类：\n\n### 内容提要\n\n"
        "在第7版《医学统计学》内容和风格的基础上，做一定的调整，严格控制全书的字数。"
        "针对临床医学本科生的培养目标，在保证统计学基本知识体系框架下，结合当今医学科研对统计学的要求和应用，"
        "侧重医学数据分析的思路和统计学应用能力的培养。\n\n### 本书目录\n\n### 作者简介\n\n### 关键词\n"
    ),
}

SOURCE_PMPHMALL = {
    "title": "【第十轮临床教材】医学统计学（第8版）",
    "url": "https://www.pmphmall.com/gdsdetail/653097-331694#1",
    "site_name": "Pmphmall",
    "authority": 3,
    "rerank_score": 1.8637,
    "date": None,
    "summary": "【第十轮临床教材】医学统计学（第8版） 李康,贺佳 人民卫生出版社 9787117363310 中文",
    "snippet": "【第十轮临床教材】医学统计学（第8版） 人民卫生出版社 9787117363310",
    "content": (
        "### 【第十轮临床教材】医学统计学（第8版）\n\n：\n\n00天 00时 00分 00秒\n\n¥49.30\n\n¥58.00\n\n"
        "李康,贺佳\n\n医学院校师生\n\n2024-07\n\n人民卫生出版社\n\n9787117363310\n\n8\n\n中文\n\n内容简介\n\n"
        "在第7版《医学统计学》内容和风格的基础上，做一定的调整，严格控制全书的字数。"
    ),
}

SOURCE_AIJIAOCAI = {
    "title": "全国大中专教材网络采选系统",
    "url": "https://aijiaocai.com/textbook/details?textbook_id=9223234#1",
    "site_name": "新华国采",
    "authority": 3,
    "rerank_score": 1.8320,
    "date": None,
    "summary": "医学统计学（第8版） / 全国高等学校五年制本科临床医学专业第十轮规划教材 定价：￥58.00 作者： 李康，贺佳 出版时间：2024-07 出版社：人民卫生出版社 9787117363310",
    "snippet": "医学统计学（第8版） / 全国高等学校五年制本科临床医学专业第十轮规划教材 9787117363310",
    "content": (
        "医学统计学（第8版） / 全国高等学校五年制本科临床医学专业第十轮规划教材\n\n"
        "定价：￥58.00\n\n作者： 李康，贺佳\n\n出版时间：2024-07\n\n出版社：人民卫生出版社\n\n"
        "首届全国教材建设奖·全国优秀教材\n\n免费配套资源 查看资源链接\n\n- 9787117363310\n- 40270088-4\n\n"
        "临床医学类\n\n本科\n\n内容简介\n\n在第7版《医学统计学》内容和风格的基础上，做一定的调整，严格控制全书的字数。\n"
    ),
}

SOURCE_DANGDANG = {
    "title": "医学统计学 第8版 李康,贺佳 编 9787117363310 人民卫生出版社",
    "url": "https://product.dangdang.com/12532060301.html#ddclick?act=&pos=1",
    "site_name": "当当网",
    "authority": 3,
    "rerank_score": 1.7554,
    "date": None,
    "summary": "医学统计学 第8版 李康,贺佳 编 9787117363310 人民卫生出版社 包 装：平装",
    "snippet": "医学统计学 第8版 李康,贺佳 编 9787117363310 人民卫生出版社",
    "content": (
        "# 医学统计学 第8版 李康,贺佳 编 9787117363310 人民卫生出版社\n\n"
        "作者:李康；贺佳\n\n出版社:人民卫生出版社\n\n出版时间:2024年05月\n\n"
        "- 开 本：16开\n- 纸 张：胶版纸\n- 是否套装：否\n- 包 装：平装\n- 国际标准书号ISBN：9787117363310\n- 页数：204\n"
    ),
}

SOURCE_THEP = {
    "title": "醫學統計學 (第8版) 台灣高等教育出版社",
    "url": "https://thep.com.tw/order/query_book.php?book_no=1671079&scopy=0#1",
    "site_name": "台灣高等教育出版社",
    "authority": 3,
    "rerank_score": 1.74,
    "date": None,
    "summary": "書名 | 醫學統計學 (第8版) 作者 | 李康 賀佳 出版社 | 人民衛生 出版年月 | 202405 頁數 | 204 ISBN | 9787117363310",
    "snippet": "書名 | 醫學統計學 (第8版) 作者 | 李康 賀佳 ISBN | 9787117363310",
    "content": (
        "簡體字書籍-詳細資料\n\n書名 |  醫學統計學 (第8版)\n\n作者 | 李康 賀佳  | 出版社 | 人民衛生\n\n"
        "出版年月 | 202405 | 頁數 | 204\n\nISBN | 9787117363310\n\n"
        "內容簡介\n\n本書的主要特點是內容簡潔，通過實例講解統計學的概念、原理和方法。\n\n"
        "作者簡介\n\n李康，教授，博士生導師，哈爾濱醫科大學衛生統計學教研室主任。\n\n"
        "目錄\n\n第一章 緒論\n第一節 醫學統計學的作用\n"
    ),
}

SOURCE_YUNTAIGO = {
    "title": "医学统计学(供基础临床预防口腔医学类专业用第8版全国高等学校教材)",
    "url": "https://yuntaigo.com/book.action?recordid=bm5uYWFtemM5Nzg3MTE3MzYzMzEw#1",
    "site_name": "芸台购",
    "authority": 3,
    "rerank_score": 1.74,
    "date": None,
    "summary": "医学统计学(供基础临床预防口腔医学类专业用第8版全国高等学校教材) 编者:李康//贺佳 ISBN：9787117363310 出版年月：2024-05 出版社：人民卫生出版社",
    "snippet": "医学统计学(供基础临床预防口腔医学类专业用第8版全国高等学校教材) 9787117363310",
    "content": (
        "## 医学统计学(供基础临床预防口腔医学类专业用第8版全国高等学校教材)\n\n编者:李康//贺佳\n\n"
        "ISBN：9787117363310\n\n单价：58.0\n\n出版年月：2024-05\n\n出版社：人民卫生出版社\n\n"
        "语种：CHI\n\n页数：204\n\n装帧：平装\n\n## 目录\n\n第一章 绪论\n第一节 医学统计学的作用\n"
        "第二节 医学统计学的基本内容\n第二章 定量数据的统计描述\n第一节 频数分布\n"
    ),
}

IRRELEVANT_PHOTOSHOP = {
    "title": "Photoshop 2026中文版标准实例教程",
    "url": "https://item.winxuan.com/1204764437#1",
    "site_name": "Winxuan",
    "authority": 3,
    "rerank_score": 1.008,
    "date": None,
    "summary": "Photoshop 2026 教程",
    "snippet": "Photoshop 2026 教程",
    "content": "Photoshop 2026 中文版标准实例教程，与本书无关的泛化结果。",
}

IRRELEVANT_AI = {
    "title": "青少年AI编程入门",
    "url": "http://tl.zxhsd.com/kgsm/ts/big5/2026/09/11/6955330.shtml#1",
    "site_name": "天龍文創圖書",
    "authority": 3,
    "rerank_score": 1.04,
    "date": None,
    "summary": "AI 编程入门",
    "snippet": "AI 编程入门",
    "content": "AI 编程入门教程，无相关 ISBN。",
}


def fixture_sources() -> list[dict]:
    """6 条相关原始结果（模拟 Search API 的 results，无 #1 片段处理由 build_sources 完成）。"""
    return [copy.deepcopy(x) for x in (SOURCE_CPPINFO, SOURCE_PMPHMALL, SOURCE_AIJIAOCAI, SOURCE_DANGDANG, SOURCE_THEP, SOURCE_YUNTAIGO)]


def fixture_search_results() -> list[dict]:
    """Search API 主查询结果：6 条相关 + 2 条无关（需被 ISBN 过滤）。"""
    return fixture_sources() + [copy.deepcopy(IRRELEVANT_PHOTOSHOP), copy.deepcopy(IRRELEVANT_AI)]


def fallback_sources() -> list[dict]:
    """补充查询（无引号 ISBN）结果：含 3 条与主查询不同的额外来源。"""
    extra = [
        {
            "title": "医学统计学(第8版) 图书馆书目",
            "url": "https://opac.example.edu.cn/book/9787117363310",
            "site_name": "某高校图书馆 OPAC",
            "authority": 5,
            "rerank_score": 1.9,
            "date": None,
            "snippet": "书名：医学统计学（第8版） 作者：李康 贺佳 出版社：人民卫生出版社 ISBN：9787117363310",
            "content": "题名：医学统计学（第8版）\n责任者：李康，贺佳\n出版社：人民卫生出版社\n出版年：2024\nISBN：9787117363310\n页数：204\n",
        },
        {
            "title": "医学统计学 第8版 李康 贺佳 人民卫生出版社",
            "url": "https://www.bookmall.com.cn/shop/index.php?act=goods&op=index&goods_id=2180000",
            "site_name": "博库网",
            "authority": 3,
            "rerank_score": 1.7,
            "date": None,
            "snippet": "医学统计学 第8版 ISBN：9787117363310 定价：58.00",
            "content": "医学统计学 第8版\nISBN：9787117363310\n定价：58.00元\n出版社：人民卫生出版社\n出版时间：2024-05\n",
        },
    ]
    return fixture_sources()[:3] + extra + fixture_sources()[3:6]


# ---------------------------------------------------------------------------
# 模型输出夹具
# ---------------------------------------------------------------------------
def make_model_output() -> dict:
    """一份与 6 条夹具来源完全匹配、可通过服务端校验的模型输出（matched，全部字段有来源）。"""
    return {
        "match_status": "matched",
        "isbn13": ISBN,
        "confidence": 0.92,
        "candidates": [],
        "book": {
            "title": "医学统计学",
            "subtitle": None,
            "original_title": None,
            "edition_statement": "第8版",
            "authors": [{"name": "李康", "role": "主编"}, {"name": "贺佳", "role": "主编"}],
            "publisher": "人民卫生出版社",
            "publish_date": "2024-05",
            "binding": "平装",
            "pages": "204",
            "price": "58.00",
            "language": "zh-CN",
            "set_name": "全国高等学校五年制本科临床医学专业第十轮规划教材",
            "volume_label": None,
            "volume_index": None,
            "volume_total": None,
            "cover_url": "https://example.com/fake-cover.jpg",
            "description": (
                "在第7版《医学统计学》内容和风格的基础上，做一定的调整，严格控制全书的字数。"
                "针对临床医学本科生的培养目标，在保证统计学基本知识体系框架下，结合当今医学科研对统计学的要求和应用，"
                "侧重医学数据分析的思路和统计学应用能力的培养。"
            ),
            "author_bio": "李康，教授，博士生导师，哈尔滨医科大学卫生统计学教研室主任。",
            "toc": [
                {"level": 1, "title": "第一章 绪论"},
                {"level": 2, "title": "第一节 医学统计学的作用"},
                {"level": 1, "title": "第二章 定量数据的统计描述"},
                {"level": 2, "title": "第一节 频数分布"},
            ],
        },
        "classification": {
            "category_l1": "医学科研",
            "category_l2": "医学统计",
            "tags": ["医学统计", "医学教材", "医院评审"],
            "ai_summary": "（ai_generated）本书为《医学统计学》第8版，系统介绍医学统计学的基本方法与临床应用。",
        },
        "missing_fields": ["subtitle", "cover_url"],
        "conflicts": [],
        "field_sources": [
            {"field": "title", "source_index": 1, "quote": "书名： 医学统计学(第8版)"},
            {"field": "edition_statement", "source_index": 1, "quote": "书名： 医学统计学(第8版)"},
            {"field": "authors", "source_index": 1, "quote": "著者： 李康 贺佳"},
            {"field": "publisher", "source_index": 2, "quote": "人民卫生出版社"},
            {"field": "publish_date", "source_index": 1, "quote": "出版时间： 2024年05月"},
            {"field": "binding", "source_index": 4, "quote": "包 装：平装"},
            {"field": "pages", "source_index": 5, "quote": "頁數 | 204"},
            {"field": "price", "source_index": 1, "quote": "定价： ￥ 58.00"},
            {"field": "language", "source_index": 2, "quote": "中文"},
            {"field": "set_name", "source_index": 3, "quote": "全国高等学校五年制本科临床医学专业第十轮规划教材"},
            {
                "field": "description",
                "source_index": 1,
                "quote": "在第7版《医学统计学》内容和风格的基础上，做一定的调整，严格控制全书的字数。",
            },
            {
                "field": "author_bio",
                "source_index": 5,
                "quote": "李康，教授，博士生導師，哈爾濱醫科大學衛生統計學教研室主任。",
            },
            {"field": "toc", "source_index": 6, "quote": "第一章 绪论"},
        ],
        "search_evidence": [
            {"source_index": 1, "supports": ["title", "authors", "publish_date", "price", "description"]},
            {"source_index": 2, "supports": ["publisher", "language"]},
            {"source_index": 3, "supports": ["set_name"]},
            {"source_index": 4, "supports": ["binding"]},
            {"source_index": 5, "supports": ["pages", "author_bio"]},
            {"source_index": 6, "supports": ["toc"]},
        ],
    }


# ---------------------------------------------------------------------------
# 模型响应构造器
# ---------------------------------------------------------------------------
def chat_body(
    content: str,
    *,
    usage: dict | None = None,
    server_tool_calls: list | None = None,
    finish_reason: str = "stop",
    model: str = "deepseek-flash",
) -> dict:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if server_tool_calls is not None:
        message["server_tool_calls"] = server_tool_calls
    return {
        "id": "mock-chat",
        "object": "chat.completion",
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": copy.deepcopy(usage or MODEL_USAGE),
    }


def search_body(results: list[dict]) -> dict:
    return {"results": copy.deepcopy(results)}


def chat_json_body(ai: dict, **kwargs: Any) -> dict:
    return chat_body(json.dumps(ai, ensure_ascii=False), **kwargs)


# ---------------------------------------------------------------------------
# 封面夹具
# ---------------------------------------------------------------------------
PMPH_PAGE_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta property="og:image" content="//image.pmphmall.com/imageServer/image/abc123_250x250!.jpg">
<title>医学统计学（第8版）</title></head><body><h1>医学统计学</h1></body></html>"""

CPPINFO_PAGE_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>医学统计学</title></head>
<body><img src="https://img.cppinfo.cn/Content/img/2024/abc_123FM.jpg" alt="封面"></body></html>"""


def jpeg_bytes(width: int = 300, height: int = 400, color: tuple[int, int, int] = (180, 40, 40)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def png_bytes(width: int = 300, height: int = 400) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGBA", (width, height), (20, 120, 80, 255)).save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Mock HTTP 服务器
# ---------------------------------------------------------------------------
class FakeServer:
    """路由 api.deepseek.com 的 search/chat 与来源页/图片请求的假服务器。

    序列项支持：dict（200 JSON）、int（HTTP 错误码）、Exception（抛出）、callable(payload/request)。
    序列只有 1 项时重复使用；多项时按顺序弹出（弹尽后重复最后一项）。
    page_responses / image_responses: {host: html|bytes|int|Exception|callable}。
    未匹配的页面/图片请求返回 404。
    """

    def __init__(
        self,
        *,
        search_sequence: list[Any] | None = None,
        chat_sequence: list[Any] | None = None,
        page_responses: dict[str, Any] | None = None,
        image_responses: dict[str, Any] | None = None,
    ) -> None:
        self.search_sequence = list(search_sequence or [])
        self.chat_sequence = list(chat_sequence or [])
        self.page_responses = dict(page_responses or {})
        self.image_responses = dict(image_responses or {})
        self.search_requests: list[dict] = []
        self.chat_requests: list[dict] = []
        self.page_requests: list[str] = []
        self.image_requests: list[str] = []

    @staticmethod
    def _next(seq: list[Any], default: Any) -> Any:
        if not seq:
            return default
        if len(seq) == 1:
            return seq[0]
        return seq.pop(0)

    def _api_response(self, seq: list[Any], payload: dict) -> httpx.Response:
        item = self._next(seq, 500)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            item = item(payload)
        if isinstance(item, httpx.Response):
            return item
        if isinstance(item, int):
            return httpx.Response(
                item, json={"error": {"message": f"mock error {item}", "code": f"mock_{item}"}}
            )
        return httpx.Response(200, json=item)

    def _raw_response(self, item: Any, request: httpx.Request) -> httpx.Response:
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            item = item(request)
        if isinstance(item, httpx.Response):
            return item
        if isinstance(item, int):
            return httpx.Response(item, text=f"mock status {item}")
        if isinstance(item, str):
            return httpx.Response(200, text=item, headers={"content-type": "text/html; charset=utf-8"})
        if isinstance(item, (bytes, bytearray)):
            return httpx.Response(200, content=bytes(item), headers={"content-type": "image/jpeg"})
        if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], (bytes, bytearray)):
            return httpx.Response(200, content=bytes(item[0]), headers={"content-type": str(item[1])})
        return httpx.Response(500, text="bad mock item")

    def handler(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host or ""
        path = request.url.path
        if host == "api.deepseek.com":
            try:
                payload = json.loads(request.content.decode("utf-8") or "{}")
            except Exception:
                payload = {}
            if path == "/v1/tools/search":
                self.search_requests.append({"payload": payload, "headers": dict(request.headers)})
                return self._api_response(self.search_sequence, payload)
            if path == "/chat/completions":
                self.chat_requests.append({"payload": payload, "headers": dict(request.headers)})
                return self._api_response(self.chat_sequence, payload)
            return httpx.Response(404, json={"error": {"message": "unknown path"}})
        if host in self.page_responses:
            self.page_requests.append(str(request.url))
            return self._raw_response(self.page_responses[host], request)
        if host in self.image_responses:
            self.image_requests.append(str(request.url))
            return self._raw_response(self.image_responses[host], request)
        accept = (request.headers.get("accept") or "").lower()
        if accept.startswith("image/"):
            self.image_requests.append(str(request.url))
        else:
            self.page_requests.append(str(request.url))
        return httpx.Response(404, text="not found")

    def default_ok(self, ai: dict | None = None, *, with_cover: bool = False) -> "FakeServer":
        """配置成“一次成功查询”的常见形态。"""
        self.search_sequence = [search_body(fixture_search_results())]
        self.chat_sequence = [chat_json_body(ai or make_model_output())]
        if with_cover:
            self.page_responses.setdefault("www.pmphmall.com", PMPH_PAGE_HTML)
            self.image_responses.setdefault("image.pmphmall.com", jpeg_bytes())
        return self


# ---------------------------------------------------------------------------
# 数据库 / 设置 / 用例
# ---------------------------------------------------------------------------
def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    base = dict(
        _env_file=None,
        data_dir=str(tmp_path / "data"),
        yijiashu_deepseek_api_key="test-key",
        deepseek_base_url="https://api.deepseek.com",
        deepseek_model="deepseek-flash",
        lookup_mode="search_api",
        lookup_timeout_seconds=5.0,
        search_timeout_seconds=5.0,
        lookup_max_content_chars=4000,
        lookup_max_sources=6,
        cover_timeout_seconds=2.0,
        cover_max_bytes=1024 * 1024,
        default_first_build_budget_cny=100.0,
        default_monthly_budget_cny=10.0,
        worker_poll_interval=0.2,
        max_auto_attempts=3,
    )
    base.update(overrides)
    settings = Settings(**base)
    settings.ensure_dirs()
    return settings


def make_session_factory(tmp_path: Path):
    db_file = tmp_path / "test.sqlite3"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, future=True)
    return engine, factory


def seed_reference(db, *, first_build_budget: float | None = None, tags: list[str] | None = None) -> None:
    for idx, (l1, children) in enumerate(TAXONOMY, start=1):
        root = Category(name=l1, sort_order=idx)
        db.add(root)
        db.flush()
        for j, l2 in enumerate(children, start=1):
            db.add(Category(name=l2, parent_id=root.id, sort_order=j))
    for name in (tags if tags is not None else SEED_TAGS):
        db.add(Tag(name=name, confirmed=True, source="seed"))
    if first_build_budget is not None:
        db.add(
            Setting(
                key=SETTINGS_KEY,
                value_json={
                    "monthly_budget_cny": 10.0,
                    "first_build_budget_cny": float(first_build_budget),
                    "lookup_mode": "search_api",
                },
            )
        )
    db.commit()


@dataclass
class Case:
    settings: Settings
    engine: Any
    SessionLocal: Any
    db: Any
    edition: Edition
    job: Job


def make_case(
    tmp_path: Path,
    *,
    settings_overrides: dict | None = None,
    edition_fields: dict | None = None,
    info_status: str = "querying",
    isbn: str = ISBN,
    isbn10: str = ISBN10,
    raw_barcode: str | None = None,
    job_payload: dict | None = None,
    mode: str = "search_api",
    title_hint: str | None = None,
    job_max_attempts: int = 3,
    first_build_budget: float | None = None,
    existing_tags: list[str] | None = None,
) -> Case:
    settings = make_settings(tmp_path, **(settings_overrides or {}))
    engine, factory = make_session_factory(tmp_path)
    db = factory()
    seed_reference(db, first_build_budget=first_build_budget, tags=existing_tags)
    fields: dict[str, Any] = dict(edition_fields or {})
    defaults: dict[str, Any] = {
        "isbn13": isbn,
        "isbn10": isbn10,
        "raw_isbn": raw_barcode or isbn,
        "info_status": info_status,
        "language": "zh-CN",
    }
    defaults.update(fields)
    edition = Edition(**defaults)
    db.add(edition)
    db.flush()
    payload: dict[str, Any] = {
        "isbn13": isbn,
        "raw_barcode": raw_barcode or isbn,
        "title_hint": title_hint,
        "mode": mode,
    }
    if job_payload:
        payload.update(job_payload)
    job = Job(
        type=JOB_TYPE_LOOKUP,
        status=JOB_QUEUED,
        target_type=JOB_TARGET_EDITION,
        target_id=edition.id,
        payload_json=payload,
        attempts=0,
        max_attempts=job_max_attempts,
        run_after=NOW,
        created_at=NOW,
    )
    db.add(job)
    db.commit()
    return Case(settings=settings, engine=engine, SessionLocal=factory, db=db, edition=edition, job=job)


def enqueue_second_job(case: Case, *, mode: str = "search_api", title_hint: str | None = None) -> Job:
    """为当前书目再创建一个 queued 任务（直接建 Job；用于轮询多任务测试）。

    说明：Lead 的 enqueue_lookup_job 会复用已有 queued 任务，无法在同一书目上同时存在两个 queued 任务，
    因此这里直接插入 Job（payload 格式与 Lead 入队一致）。
    """
    case.db.expire_all()
    edition = case.db.get(Edition, case.edition.id)
    payload: dict[str, Any] = {
        "isbn13": edition.isbn13 or ISBN,
        "raw_barcode": edition.raw_isbn or edition.isbn13 or ISBN,
        "title_hint": title_hint,
        "mode": mode,
    }
    job = Job(
        type=JOB_TYPE_LOOKUP,
        status=JOB_QUEUED,
        target_type=JOB_TARGET_EDITION,
        target_id=edition.id,
        payload_json=payload,
        attempts=0,
        max_attempts=3,
        run_after=NOW,
        created_at=NOW,
    )
    case.db.add(job)
    case.db.commit()
    case.job = job
    return job


def run_worker(
    case: Case,
    server: FakeServer | Any,
    *,
    now: datetime = NOW,
    job_id: Any = "default",
    cover: bool = False,
    resolve_host: Any = None,
    deepseek: DeepSeekClient | None = None,
) -> list[dict]:
    """用真实 worker.run_once + MockTransport 执行任务；返回结果列表。"""
    handler = server.handler if isinstance(server, FakeServer) else server

    def _fake_resolve(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(10.0),
        follow_redirects=False,
    )
    ds = deepseek or DeepSeekClient(case.settings, http_client=client)
    try:
        results = worker.run_once(
            settings=case.settings,
            job_id=(case.job.id if job_id == "default" else job_id),
            session_factory=case.SessionLocal,
            deepseek=ds,
            http_client=client,
            now_fn=lambda: now,
            resolve_host=resolve_host or _fake_resolve,
            cover_enabled=cover,
        )
    finally:
        client.close()
    case.db.expire_all()
    return results


# ---------------------------------------------------------------------------
# 断言辅助
# ---------------------------------------------------------------------------
def db_job(case: Case, job_id: int | None = None) -> Job:
    case.db.expire_all()
    return case.db.get(Job, job_id if job_id is not None else case.job.id)


def db_edition(case: Case, edition_id: int | None = None) -> Edition:
    case.db.expire_all()
    return case.db.get(Edition, edition_id if edition_id is not None else case.edition.id)


def usage_rows(case: Case, job_id: int | None = None) -> list:
    from app.models import AiUsage

    case.db.expire_all()
    jid = job_id if job_id is not None else case.job.id
    return list(case.db.scalars(select(AiUsage).where(AiUsage.job_id == jid).order_by(AiUsage.id)).all())


def lookup_results(case: Case, job_id: int | None = None) -> list:
    from app.models import LookupResult

    case.db.expire_all()
    jid = job_id if job_id is not None else case.job.id
    return list(case.db.scalars(select(LookupResult).where(LookupResult.job_id == jid).order_by(LookupResult.id)).all())


def latest_result(case: Case, job_id: int | None = None):
    rows = lookup_results(case, job_id)
    return rows[-1] if rows else None


def authors_of(case: Case, edition_id: int | None = None) -> list[dict]:
    from app.services import rules

    ed = db_edition(case, edition_id)
    case.db.refresh(ed, ["contributor_links"])
    return rules.get_authors(ed)


def tags_of(case: Case, edition_id: int | None = None) -> list[str]:
    ed = db_edition(case, edition_id)
    case.db.refresh(ed, ["tag_links"])
    return [link.tag.name for link in ed.tag_links if link.tag is not None]


def make_web_tool_calls(
    sources: list[dict] | None = None,
    *,
    queries: list[str] | None = None,
    include_page: bool = False,
    rich_snippets: bool = False,
) -> list[dict]:
    """构造 web_tools 响应的 server_tool_calls（sources + 可选 open_page）。

    rich_snippets=True 时用夹具的完整正文作为工具返回 snippet（用于演示“真实 URL 可验证”的正向场景）。
    """
    srcs = sources if sources is not None else fixture_sources()
    call_sources = [
        {
            "type": "url",
            "url": s["url"],
            "title": s["title"],
            "snippet": (s.get("content") if rich_snippets else s.get("snippet")) or "",
            "site_name": s.get("site_name") or "",
            "published_at": None,
        }
        for s in srcs
    ]
    calls: list[dict] = [
        {
            "index": 0,
            "id": "srvtoolu_mock_1",
            "type": "deepseek_web_search",
            "kind": "search",
            "action": {"type": "search", "queries": queries or [f'"{ISBN}" 图书']},
            "status": "completed",
            "sources": call_sources,
        }
    ]
    if include_page:
        calls.append(
            {
                "index": 1,
                "id": "srvtoolu_mock_2",
                "type": "deepseek_web_search",
                "kind": "deep_search",
                "action": {"type": "open_page"},
                "status": "completed",
                "page": {"url": srcs[0]["url"], "title": srcs[0]["title"], "published_at": None},
            }
        )
    return [{"index": 0, "calls": calls}]


def make_web_model_output(*, rewrite_urls: bool = False) -> dict:
    """web_tools 模式的模型输出（URL 引用）；rewrite_urls=True 时模拟模型改写来源 URL。"""
    ai = make_model_output()
    srcs = fixture_sources()
    real_urls = [s["url"].split("#")[0] for s in srcs]
    field_quotes = {fs["field"]: fs["quote"] for fs in ai["field_sources"]}
    fields = [
        "title", "edition_statement", "authors", "publisher", "publish_date", "binding",
        "pages", "price", "language", "set_name", "description", "author_bio", "toc",
    ]
    # 每个字段对应的真实来源（与夹具 6 条来源一致）
    source_for_field = [0, 0, 0, 1, 0, 3, 4, 0, 1, 2, 0, 4, 5]
    rewritten = [
        "https://www.cppinfo.cn/",
        "https://www.pmphmall.com/",
        "https://www.aijiaocai.com/",
        "https://www.dangdang.com/",
        "https://www.thep.com.tw/",
        "https://www.yuntaigo.com/",
    ]
    new_field_sources = []
    for field, src_idx in zip(fields, source_for_field):
        url = rewritten[src_idx] if rewrite_urls else real_urls[src_idx]
        new_field_sources.append({"field": field, "url": url, "quote": field_quotes.get(field, "")})
    ai["field_sources"] = new_field_sources
    if rewrite_urls:
        ai["search_evidence"] = [
            {"url": rewritten[i % len(rewritten)], "title": srcs[i % len(srcs)]["title"], "supports": ["title"]}
            for i in range(3)
        ]
    else:
        ai["search_evidence"] = [
            {"url": real_urls[0], "title": srcs[0]["title"], "supports": ["title", "authors", "publisher"]},
            {"url": real_urls[1], "title": srcs[1]["title"], "supports": ["publisher", "language"]},
            {"url": real_urls[2], "title": srcs[2]["title"], "supports": ["set_name"]},
            {"url": real_urls[3], "title": srcs[3]["title"], "supports": ["binding"]},
            {"url": real_urls[4], "title": srcs[4]["title"], "supports": ["pages", "author_bio"]},
            {"url": real_urls[5], "title": srcs[5]["title"], "supports": ["toc"]},
        ]
    return ai


def expected_model_cost(usage: dict | None = None, *, now: datetime = NOW) -> float:
    return float(pricing.compute_model_cost(usage or MODEL_USAGE, pricing.determine_tier(now))["cost"])
