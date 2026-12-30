from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from backend.security import get_current_user, get_current_admin, require_role
from sqlalchemy import text
from backend.database import engine
from backend.routes.request import ALLOWED_REQUEST_STATUSES

router = APIRouter()


@router.get("/{request_id}")
def get_request_history(request_id: int, user: dict = Depends(get_current_user)):
    role = user["role"]

    with engine.connect() as conn:
        if role == "admin":
            exists = conn.execute(
                text("SELECT 1 FROM assistance_requests WHERE request_id = :request_id"),
                {"request_id": request_id}
            ).fetchone()
            if not exists:
                raise HTTPException(status_code=404, detail="Request Not Found")

            result = conn.execute(
                text("""
                    SELECT rsh.*
                    FROM request_status_history rsh
                    WHERE rsh.request_id = :request_id
                    ORDER BY rsh.updated_at ASC
                """),
                {"request_id": request_id}
            )
        elif role == "community_user":
            owned = conn.execute(
                text("SELECT 1 FROM assistance_requests WHERE request_id = :request_id AND user_id = :user_id"),
                {"request_id": request_id, "user_id": user["user_id"]}
            ).fetchone()
            if not owned:
                exists = conn.execute(
                    text("SELECT 1 FROM assistance_requests WHERE request_id = :request_id"),
                    {"request_id": request_id}
                ).fetchone()
                if exists:
                    raise HTTPException(status_code=403, detail="Forbidden: Cannot view history for another user's request")
                raise HTTPException(status_code=404, detail="Request Not Found")

            result = conn.execute(
                text("""
                    SELECT rsh.*
                    FROM request_status_history rsh
                    INNER JOIN assistance_requests ar
                        ON rsh.request_id = ar.request_id
                    WHERE rsh.request_id = :request_id
                      AND ar.user_id = :user_id
                    ORDER BY rsh.updated_at ASC
                """),
                {"request_id": request_id, "user_id": user["user_id"]}
            )
        elif role == "staff":
            assigned = conn.execute(
                text("SELECT 1 FROM distributions WHERE request_id = :request_id AND staff_id = :staff_id LIMIT 1"),
                {"request_id": request_id, "staff_id": user["user_id"]}
            ).fetchone()
            if not assigned:
                exists = conn.execute(
                    text("SELECT 1 FROM assistance_requests WHERE request_id = :request_id"),
                    {"request_id": request_id}
                ).fetchone()
                if exists:
                    raise HTTPException(status_code=403, detail="Forbidden: Request is not assigned to you")
                raise HTTPException(status_code=404, detail="Request Not Found")

            result = conn.execute(
                text("""
                    SELECT rsh.*
                    FROM request_status_history rsh
                    WHERE rsh.request_id = :request_id
                      AND EXISTS (
                          SELECT 1
                          FROM distributions d
                          WHERE d.request_id = rsh.request_id
                            AND d.staff_id = :staff_id
                      )
                    ORDER BY rsh.updated_at ASC
                """),
                {"request_id": request_id, "staff_id": user["user_id"]}
            )
        else:
            raise HTTPException(status_code=403, detail="Forbidden: insufficient permissions")

        history = []

        for row in result:
            history.append({
                "history_id": row.history_id,
                "request_id": row.request_id,
                "updated_by": row.updated_by,
                "status": row.status,
                "remarks": row.remarks,
                "updated_at": str(row.updated_at)
            })

        return history


@router.post("/create")
def create_history(
    request_id: int,
    status: str,
    remarks: str,
    updated_by: Optional[int] = None,
    admin: dict = Depends(get_current_admin)
):
    normalized_status = status.strip().lower()
    if normalized_status not in ALLOWED_REQUEST_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status. Allowed values: {', '.join(sorted(ALLOWED_REQUEST_STATUSES))}"
        )

    with engine.begin() as conn:
        exists = conn.execute(
            text("SELECT 1 FROM assistance_requests WHERE request_id = :request_id"),
            {"request_id": request_id}
        ).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="Request Not Found")

        conn.execute(
            text("""
                INSERT INTO request_status_history
                (
                    request_id,
                    updated_by,
                    status,
                    remarks
                )
                VALUES
                (
                    :request_id,
                    :updated_by,
                    :status,
                    :remarks
                )
            """),
            {
                "request_id": request_id,
                "updated_by": admin["user_id"],
                "status": normalized_status,
                "remarks": remarks
            }
        )

    return {
        "message": "History Record Created"
    }