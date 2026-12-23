"""AI 服务与预算设置。"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import get_current_user, get_request_id
from ..errors import AppError
from ..models import User
from ..schemas import AISettingsPatch
from ..services import notify as notify_service
from ..services.ai_key import normalize_api_key, resolve_api_key, set_db_api_key
from ..services.audit import record_audit
from ..services.budget import ai_settings_payload, get_ai_settings, save_ai_settings

router = APIRouter(tags=["settings"])


@router.get("/settings/ai")
def get_ai_settings_api(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return ai_settings_payload(db)


@router.patch("/settings/ai")
def patch_ai_settings(
    payload: AISettingsPatch,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    before_ai = get_ai_settings(db)
    before_key, before_source = resolve_api_key(db)
    patch = payload.model_dump(exclude_unset=True)

    # 独立 API Key：省略/None 不修改；空字符串清除；非空保存到本机设置表（不落日志/审计明文）。
    key_patch_present = "api_key" in patch and patch["api_key"] is not None
    if key_patch_present:
        raw_key = patch.pop("api_key")
        new_key = normalize_api_key(raw_key)
        if new_key and any(ch.isspace() for ch in new_key):
            raise AppError(422, "VALIDATION_ERROR", "API Key 不能包含空格或换行", {"field": "api_key"})
        set_db_api_key(db, new_key, actor_id=user.id)
    else:
        patch.pop("api_key", None)

    save_ai_settings(db, patch, actor_id=user.id)
    after_ai = get_ai_settings(db)
    after_key, after_source = resolve_api_key(db)

    before_audit = {**before_ai, "api_key_configured": bool(before_key), "api_key_source": before_source}
    after_audit = {**after_ai, "api_key_configured": bool(after_key), "api_key_source": after_source}
    if key_patch_present:
        after_audit["api_key_changed"] = True
    record_audit(
        db,
        user.id,
        "settings.ai.update",
        "settings",
        None,
        before=before_audit,
        after=after_audit,
        request_id=request_id,
    )
    db.commit()
    return ai_settings_payload(db)


@router.post("/settings/notify/test")
def send_notify_test(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """发送一封测试邮件，验证自动月报失败通知的 SMTP 配置（不返回密码）。"""
    result = notify_service.send_test_email()
    record_audit(
        db,
        user.id,
        "settings.notify.test",
        "settings",
        None,
        after={
            "sent": bool(result.get("sent")),
            "skipped": bool(result.get("skipped")),
            "recipients": len(result.get("to") or []),
            "error": result.get("error"),
        },
        request_id=request_id,
    )
    db.commit()
    return result
