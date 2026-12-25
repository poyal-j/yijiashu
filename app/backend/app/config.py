"""应用配置。密钥只从环境变量/.env 读取，不进入响应或日志。"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[1]
APP_DIR = Path(__file__).resolve().parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: str = "development"
    app_name: str = "一架书"
    app_base_url: str = "http://127.0.0.1:8000"
    data_dir: str = "./data"
    database_url: str = ""
    session_secret: str = "change-me-in-env"
    cookie_secure: str = "auto"  # auto / true / false
    session_ttl_days: int = 30

    # 图书管理工具专用 API Key：字段名不同，仅从 YIJIASHU_DEEPSEEK_API_KEY 读取；
    # 与 DSH 共用的 DEEPSEEK_API_KEY 是另一个环境变量，不会被本工具读取（extra=ignore）。
    # 运行时优先级：界面配置（本机数据库设置表）> 该专用环境变量 > 未配置。
    yijiashu_deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-flash"
    lookup_mode: str = "search_api"
    lookup_timeout_seconds: float = 120.0
    search_timeout_seconds: float = 30.0
    lookup_max_content_chars: int = 4000
    # P0 校准：两段检索（ISBN + ISBN 版次）合并后最多采用 8 个来源（约 0.04–0.05 元/本）
    lookup_max_sources: int = 8

    default_monthly_budget_cny: float = 10.0
    default_first_build_budget_cny: float = 100.0
    worker_poll_interval: float = 1.0
    max_auto_attempts: int = 3

    seed_member_password: str = "change-me-8plus"
    dev_show_credentials: bool = False
    # P0/A01 入库验证已结束并归档后设为 false：关闭 /api/p0/*、P0 扫码模式、P0 页面入口；
    # 已完成批次样本冻结，仍可编辑书目资料，不影响 A01 信息完善与 A02 入库。
    p0_validation_enabled: bool = True

    cover_max_bytes: int = 8 * 1024 * 1024
    # 用户手动上传/拍摄封面（原始图片体积上限；前端会先压缩，后端再校验与转 JPEG）
    cover_upload_max_bytes: int = 12 * 1024 * 1024
    cover_timeout_seconds: float = 10.0

    # ---- V1.0 补齐：电子书 / 导入导出 / 备份 ----
    ebook_max_bytes: int = 300 * 1024 * 1024
    import_max_bytes: int = 5 * 1024 * 1024
    import_max_rows: int = 2000
    backup_enabled: bool = True
    backup_hour: int = 3
    backup_keep_days: int = 14
    # 留空时使用 data/backups；可设为工作室 PC 上的其他备份目录
    backup_dir: str = ""

    # ---- V1.2 书架拍照整理（识别—校对—应用）----
    # 功能开关：默认关闭，入口不显示；开发/演练环境显式设为 true。
    rearrange_enabled: bool = False
    rearrange_max_photos_per_level: int = 3
    rearrange_max_photo_bytes: int = 20 * 1024 * 1024
    rearrange_recognize_timeout_seconds: float = 180.0
    rearrange_vision_max_tokens: int = 8000
    # 费用估算（元/百万 tokens，按空闲时段配置；仅用于任务内估算，不参与计费）
    rearrange_input_price_per_m_cny: float = 1.0
    rearrange_output_price_per_m_cny: float = 4.0
    rearrange_cost_soft_cap_cny: float = 50.0

    # ---- V1.1 自动月报失败重试 + 邮件通知 ----
    research_max_attempts: int = 3          # 含首次尝试；连续失败达到该次数后发邮件
    research_retry_delay_minutes: int = 15  # 每次失败后的重试间隔
    # 邮件通知（SMTP）；未配置 SMTP_HOST / SMTP_TO 时只记录提示，不会外发邮件。
    # 推荐使用邮箱服务商的“授权码/应用专用密码”，不要把日常登录密码写进 .env。
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_to: str = ""                       # 收件人，可多个（逗号/分号分隔）
    smtp_use_ssl: bool = True               # true: SMTPS(465)；false 时可用 STARTTLS(587)
    smtp_starttls: bool = False
    smtp_timeout_seconds: int = 15
    notify_email_enabled: bool = True

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() in {"production", "prod"}

    @property
    def data_path(self) -> Path:
        p = Path(self.data_dir)
        if not p.is_absolute():
            p = BACKEND_DIR / p
        return p

    @property
    def covers_path(self) -> Path:
        return self.data_path / "covers"

    @property
    def ebooks_path(self) -> Path:
        return self.data_path / "ebooks"

    @property
    def rearrange_path(self) -> Path:
        """整理任务照片存放在 covers/rearrange 下，复用现有备份/恢复对 covers 的覆盖。"""
        return self.covers_path / "rearrange"

    @property
    def deepseek_api_key(self) -> str:
        """兼容旧读取点：只返回图书工具专用 Key（YIJIASHU_DEEPSEEK_API_KEY / 字段 yijiashu_deepseek_api_key），
        绝不读取 DSH 共用的 DEEPSEEK_API_KEY。"""
        return self.yijiashu_deepseek_api_key

    @property
    def backups_path(self) -> Path:
        return self.data_path / "backups"

    @property
    def backup_path(self) -> Path:
        """备份实际输出目录：BACKUP_DIR 可指向工作室 PC 的其他磁盘/目录。"""
        raw = (self.backup_dir or "").strip()
        if not raw:
            return self.backups_path
        p = Path(raw)
        if not p.is_absolute():
            p = BACKEND_DIR / p
        return p

    @property
    def db_path(self) -> Path:
        if self.database_url.startswith("sqlite:///"):
            return Path(self.database_url[len("sqlite:///"):])
        return self.data_path / "library.sqlite3"

    @property
    def database_url_resolved(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{self.db_path.as_posix()}"

    def ensure_dirs(self) -> None:
        for p in (self.data_path, self.covers_path, self.ebooks_path, self.backups_path):
            p.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    s.ensure_dirs()
    return s
