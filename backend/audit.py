import logging
from sqlalchemy import text
from backend.database import engine

logger = logging.getLogger(__name__)


def log_audit(user: dict, action_description: str, *, raise_on_error: bool = False) -> bool:
    user_id = user["user_id"]
    user_role = user["role"]

    try:
        with engine.begin() as conn:
            # Fetch actor display name from first_name + last_name (users table has no full_name column)
            result = conn.execute(
                text(
                    "SELECT CONCAT_WS(' ', first_name, last_name) AS full_name "
                    "FROM users WHERE user_id = :uid"
                ),
                {"uid": user_id},
            ).fetchone()

            resolved_name = (result.full_name or "").strip() if result else ""
            user_name = (resolved_name or "Unknown User")[:100]
            safe_description = str(action_description or "")[:255]

            conn.execute(
                text("""
                    INSERT INTO audit_logs (user_id, user_name, user_role, action_description, timestamp)
                    VALUES (:uid, :uname, :urole, :action, CURRENT_TIMESTAMP)
                """),
                {
                    "uid": user_id,
                    "uname": user_name,
                    "urole": str(user_role)[:50],
                    "action": safe_description,
                },
            )
        return True
    except Exception as e:
        logger.exception("Audit log failed: %s", e)
        if raise_on_error:
            raise
        return False
