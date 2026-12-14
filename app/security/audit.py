"""Append audit records inside the caller's domain transaction."""

from sqlalchemy.orm import Session

from app.db.models import AdminAudit


def record_admin_change(
    session: Session,
    *,
    actor: str,
    action: str,
    object_type: str,
    object_id: str,
    reason: str | None = None,
) -> AdminAudit:
    record = AdminAudit(
        actor=actor,
        action=action,
        object_type=object_type,
        object_id=object_id,
        reason=reason,
        change_json={},
    )
    session.add(record)
    return record
