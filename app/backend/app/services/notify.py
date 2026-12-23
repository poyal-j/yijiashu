"""V1.1 邮件通知（自动月报连续失败达到上限时提醒排查）。

配置全部来自环境变量 / .env（不保存到数据库，不写日志/审计/响应）：
- SMTP_HOST / SMTP_PORT / SMTP_USERNAME / SMTP_PASSWORD / SMTP_FROM / SMTP_TO
- SMTP_USE_SSL（默认 true，465）/ SMTP_STARTTLS（默认 false，587 时设为 true）
- NOTIFY_EMAIL_ENABLED（默认 true）；未配置 SMTP_HOST 或 SMTP_TO 时不外发，只返回 skipped。
"""
from __future__ import annotations

import re
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any

from ..config import Settings, get_settings

BEIJING_TZ = timezone(timedelta(hours=8))


def _split_recipients(raw: str) -> list[str]:
    return [item.strip() for item in re.split(r"[,;，；\s]+", raw or "") if item.strip()]


def email_recipients(settings: Settings | None = None) -> list[str]:
    settings = settings or get_settings()
    return _split_recipients(getattr(settings, "smtp_to", "") or "")


def _from_address(settings: Settings) -> str:
    return (getattr(settings, "smtp_from", "") or getattr(settings, "smtp_username", "") or "").strip()


def email_configured(settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    if not bool(getattr(settings, "notify_email_enabled", True)):
        return False
    return bool(
        (getattr(settings, "smtp_host", "") or "").strip()
        and email_recipients(settings)
        and _from_address(settings)
    )


def notify_email_summary(settings: Settings | None = None) -> dict[str, Any]:
    """供 AI 设置界面展示（不含密码）。"""
    settings = settings or get_settings()
    recipients = email_recipients(settings)
    return {
        "notify_email_enabled": bool(getattr(settings, "notify_email_enabled", True)),
        "notify_email_configured": email_configured(settings),
        "notify_email_to": recipients,
        "notify_email_from": _from_address(settings),
        "smtp_host": (getattr(settings, "smtp_host", "") or "").strip(),
        "smtp_port": int(getattr(settings, "smtp_port", 465) or 465),
    }


def _safe_err(exc: Exception, settings: Settings) -> str:
    text = f"{type(exc).__name__}: {exc}"
    password = getattr(settings, "smtp_password", "") or ""
    if password:
        text = text.replace(password, "***")
    return text[:300]


def send_email(settings: Settings, subject: str, body: str) -> dict[str, Any]:
    """发送纯文本邮件；任何失败都返回结果而不抛出，便于写入报告/审计。"""
    recipients = email_recipients(settings)
    from_addr = _from_address(settings)
    result: dict[str, Any] = {
        "sent": False,
        "skipped": False,
        "error": None,
        "to": recipients,
        "from": from_addr,
    }
    if not bool(getattr(settings, "notify_email_enabled", True)):
        result["skipped"] = True
        result["error"] = "邮件通知已关闭（NOTIFY_EMAIL_ENABLED=false）"
        return result
    host = (getattr(settings, "smtp_host", "") or "").strip()
    if not host or not recipients or not from_addr:
        result["skipped"] = True
        result["error"] = "未配置邮件通知（需设置 SMTP_HOST、SMTP_TO，以及 SMTP_FROM 或 SMTP_USERNAME）"
        return result
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)
    port = int(getattr(settings, "smtp_port", 465) or 465)
    timeout = int(getattr(settings, "smtp_timeout_seconds", 15) or 15)
    use_ssl = bool(getattr(settings, "smtp_use_ssl", True))
    use_starttls = bool(getattr(settings, "smtp_starttls", False))
    username = (getattr(settings, "smtp_username", "") or "").strip()
    password = getattr(settings, "smtp_password", "") or ""
    server: smtplib.SMTP | None = None
    try:
        context = ssl.create_default_context()
        if use_ssl:
            server = smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
        else:
            server = smtplib.SMTP(host, port, timeout=timeout)
            if use_starttls:
                server.starttls(context=context)
        if username:
            server.login(username, password)
        server.send_message(msg)
        result["sent"] = True
        return result
    except Exception as exc:  # noqa: BLE001 - 邮件失败不影响主流程
        result["error"] = _safe_err(exc, settings)
        return result
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:  # pragma: no cover
                pass


def _beijing_text(dt: datetime | None) -> str:
    if dt is None:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


def build_research_failure_email(report: Any, settings: Settings) -> tuple[str, str]:
    period = getattr(report, "period", "") or "—"
    attempts = int(getattr(report, "attempt_count", 0) or 0)
    max_attempts = int(getattr(report, "max_attempts", 0) or 0)
    error = (getattr(report, "error", "") or "未知错误").strip()
    finished = getattr(report, "finished_at", None)
    base_url = (getattr(settings, "app_base_url", "") or "http://127.0.0.1:8000").rstrip("/")
    subject = f"【一架书】自动月报连续失败 {attempts} 次，请排查（{period}）"
    body = f"""自动月报在 {period} 已连续失败 {attempts} 次（重试上限 {max_attempts} 次），已停止自动重试。

最近一次失败时间：{_beijing_text(finished)}（北京时间）
最近一次失败原因：{error}

请按以下顺序排查：
1. 打开「我的 → AI 服务与用量」，确认图书工具独立 DeepSeek API Key 仍有效、账户余额/额度正常；
2. 检查「月度预算」是否已用尽（月度调研从月度预算扣除，不会占用首次建库预算）；如已用尽可提高预算或等待下月重置；
3. 确认本机网络可访问 DeepSeek、worker 进程正在运行、系统时间正确；
4. 修复后可在「发现」页手动重新生成一次月报（手动报告独立记录，不会占用自动月报的重试次数）。

发现页：{base_url}/discover
排查记录：可在「我的 → 入库与卖出记录 → 发现」查看每次生成/重试结果。

（本邮件由系统自动发送，不包含 API Key、提示词原文或馆藏明细。）
"""
    return subject, body


def send_research_failure_email(settings: Settings, report: Any) -> dict[str, Any]:
    subject, body = build_research_failure_email(report, settings)
    return send_email(settings, subject, body)


def send_test_email(settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    now = datetime.now(timezone.utc)
    subject = "【一架书】邮件通知测试"
    body = f"""这是一封来自「一架书」的测试邮件。

发送时间：{_beijing_text(now)}（北京时间）
收件人：{", ".join(email_recipients(settings)) or "（未配置）"}

收到本邮件说明 SMTP 配置可用。以后自动月报连续失败达到重试上限时，系统会向该收件人发送提醒邮件，便于及时排查 API Key、预算、网络或 worker 问题。

（本邮件不包含任何 API Key 或敏感配置。）
"""
    return send_email(settings, subject, body)
