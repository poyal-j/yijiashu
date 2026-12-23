"""审计日志辅助。"""
from __future__ import annotations

from sqlalchemy.orm import Session

from ..models import AuditLog


def record_audit(
    db: Session,
    actor_id: int | None,
    action: str,
    entity_type: str,
    entity_id: int | None = None,
    *,
    before: dict | None = None,
    after: dict | None = None,
    request_id: str | None = None,
) -> None:
    db.add(
        AuditLog(
            actor_id=actor_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            before_json=before,
            after_json=after,
            request_id=request_id,
        )
    )
