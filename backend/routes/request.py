from backend.audit import log_audit
from fastapi import APIRouter
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from sqlalchemy import text
from backend.database import engine
from typing import Optional
from backend.security import get_current_user, get_current_admin, get_current_customer, require_role

router = APIRouter()


ALLOWED_REQUEST_STATUSES = {
    "pending",
    "awaiting_confirmation",
    "processing",
    "awaiting_verification",
    "completed",
    "rejected",
    "cancelled",
}

CUSTOMER_ALLOWED_PRIORITIES = {"low", "medium", "high"}
ADMIN_ALLOWED_PRIORITIES = {"low", "medium", "high", "critical"}


def _normalize_priority(raw_priority: str, *, allowed: set[str]) -> str:
    """Normalize and validate request priority against an explicit allowlist."""
    normalized = (raw_priority or "").strip().lower()
    if normalized not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid priority level. Allowed values: {', '.join(sorted(allowed))}."
        )
    return normalized


class CreateRequestData(BaseModel):
    user_id: Optional[int] = None  # ignored; owner is always derived from authenticated JWT
    assistance_type: str
    barangay: str
    city: str
    province: Optional[str] = None # Made optional to handle blank province fields
    region: str
    request_details: str
    priority: str
    calamity_type: str
    specific_address: str
    requested_items_summary: Optional[str] = None


@router.get("/")
def get_requests(user: dict = Depends(require_role(["admin", "staff"]))):
    params = {}
    if user["role"] == "staff":
        query = text("""
            SELECT
                ar.*,
                c.category_name,
                l.location_name,
                CONCAT_WS(' ', u.first_name, u.last_name) AS full_name,
                CONCAT_WS(' ', staff.first_name, staff.last_name) AS assigned_staff

            FROM assistance_requests ar

            INNER JOIN (
                SELECT DISTINCT request_id, staff_id
                FROM distributions
                WHERE staff_id = :staff_id
            ) d
                ON ar.request_id = d.request_id

            LEFT JOIN categories c
                ON ar.category_id = c.category_id

            LEFT JOIN locations l
                ON ar.location_id = l.location_id

            LEFT JOIN users u
                ON ar.user_id = u.user_id

            LEFT JOIN users staff
                ON d.staff_id = staff.user_id

            ORDER BY ar.request_id DESC
        """)
        params["staff_id"] = user["user_id"]
    else:
        query = text("""
            SELECT
                ar.*,
                c.category_name,
                l.location_name,
                CONCAT_WS(' ', u.first_name, u.last_name) AS full_name,
                CONCAT_WS(' ', staff.first_name, staff.last_name) AS assigned_staff

            FROM assistance_requests ar

            LEFT JOIN categories c
                ON ar.category_id = c.category_id

            LEFT JOIN locations l
                ON ar.location_id = l.location_id

            LEFT JOIN users u
                ON ar.user_id = u.user_id

            LEFT JOIN (
                SELECT d1.request_id, d1.staff_id
                FROM distributions d1
                INNER JOIN (
                    SELECT request_id, MAX(distribution_id) AS latest_distribution_id
                    FROM distributions
                    GROUP BY request_id
                ) latest
                    ON d1.distribution_id = latest.latest_distribution_id
            ) d
                ON ar.request_id = d.request_id

            LEFT JOIN users staff
                ON d.staff_id = staff.user_id

            ORDER BY ar.request_id DESC
        """)

    with engine.connect() as conn:
        result = conn.execute(query, params)

        requests = []

        for row in result:
            requests.append({
                "request_id": row.request_id,
                "user_id": row.user_id,
                "full_name": row.full_name,
                "category_id": row.category_id,
                "category_name": row.category_name,
                "location_id": row.location_id,
                "location_name": row.location_name,
                "request_details": row.request_details,
                "priority_level": row.priority_level,
                "status": row.status,
                "rejection_reason": row.rejection_reason,
                "admin_feedback": getattr(row, 'admin_feedback', None),
                "user_feedback": getattr(row, 'user_feedback', None),
                "feedback_rating": getattr(row, 'feedback_rating', None),
                "requested_items_summary": getattr(row, 'requested_items_summary', None),
                "assigned_staff": row.assigned_staff,
                "calamity_type": row.calamity_type,
                "specific_address": row.specific_address,
                "date_requested": str(row.date_requested)
            })

        return requests


@router.get("/{request_id}")
def get_request(request_id: int, user: dict = Depends(get_current_user)):
    role = user["role"]
    base_select = """
        SELECT
            ar.*,
            c.category_name,
            l.location_name,
            l.barangay,
            l.city,
            l.province,
            l.region

        FROM assistance_requests ar

        LEFT JOIN categories c
            ON ar.category_id = c.category_id

        LEFT JOIN locations l
            ON ar.location_id = l.location_id
    """

    with engine.connect() as conn:
        if role == "admin":
            row = conn.execute(
                text(base_select + " WHERE ar.request_id = :request_id"),
                {"request_id": request_id}
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Request Not Found")
        elif role == "community_user":
            row = conn.execute(
                text(base_select + " WHERE ar.request_id = :request_id AND ar.user_id = :user_id"),
                {"request_id": request_id, "user_id": user["user_id"]}
            ).fetchone()
            if not row:
                exists = conn.execute(
                    text("SELECT 1 FROM assistance_requests WHERE request_id = :request_id"),
                    {"request_id": request_id}
                ).fetchone()
                if exists:
                    raise HTTPException(status_code=403, detail="Forbidden: Cannot view other users' requests")
                raise HTTPException(status_code=404, detail="Request Not Found")
        elif role == "staff":
            row = conn.execute(
                text(
                    base_select
                    + " WHERE ar.request_id = :request_id"
                    + " AND EXISTS ("
                    + " SELECT 1 FROM distributions d"
                    + " WHERE d.request_id = ar.request_id AND d.staff_id = :staff_id"
                    + " )"
                ),
                {"request_id": request_id, "staff_id": user["user_id"]}
            ).fetchone()
            if not row:
                exists = conn.execute(
                    text("SELECT 1 FROM assistance_requests WHERE request_id = :request_id"),
                    {"request_id": request_id}
                ).fetchone()
                if exists:
                    raise HTTPException(status_code=403, detail="Forbidden: Request is not assigned to you")
                raise HTTPException(status_code=404, detail="Request Not Found")
        else:
            raise HTTPException(status_code=403, detail="Forbidden: insufficient permissions")

        return {
            "request_id": row.request_id,
            "user_id": row.user_id,
            "category_id": row.category_id,
            "category_name": row.category_name,
            "location_id": row.location_id,
            "location_name": row.location_name,
            "barangay": row.barangay,
            "city": row.city,
            "province": row.province,
            "region": row.region,
            "request_details": row.request_details,
            "priority_level": row.priority_level,
            "status": row.status,
            "rejection_reason": row.rejection_reason,
            "calamity_type": row.calamity_type,
            "specific_address": row.specific_address,
            "requested_items_summary": getattr(row, 'requested_items_summary', None),
            "date_requested": str(row.date_requested)
        }


@router.post("/create")
def create_request(data: CreateRequestData, customer: dict = Depends(get_current_customer)):
    authenticated_user_id = customer["user_id"]
    assistance_type = data.assistance_type.strip()
    barangay = data.barangay.strip()
    city = data.city.strip()
    
    # Handle missing/blank province (e.g. for NCR / Metro Manila requests)
    province = data.province.strip() if data.province else "Metro Manila"
    if not province:
        province = "Metro Manila"

    region = data.region.strip()

    location = f"{barangay}, {city}, {province}, {region}"
    request_details = data.request_details.strip()

    category_mapping = {
        "Food": "Food",
        "Water": "Water",
        "Shelter": "Shelter",
        "Medicine": "Medicine",
        "Other": "Other"
    }

    if len(request_details) < 30:
        raise HTTPException(
            status_code=400,
            detail="Request details must be at least 30 characters."
        )

    if assistance_type not in category_mapping:
        raise HTTPException(
            status_code=400,
            detail="Invalid assistance type."
        )

    database_priority = _normalize_priority(data.priority, allowed=CUSTOMER_ALLOWED_PRIORITIES)

    if not location:
        raise HTTPException(
            status_code=400,
            detail="Location is required."
        )

    if not request_details:
        raise HTTPException(
            status_code=400,
            detail="Request details are required."
        )

    category_name = category_mapping[assistance_type]

    with engine.begin() as conn:
        user_result = conn.execute(
            text("""
                SELECT user_id
                FROM users
                WHERE user_id = :user_id
            """),
            {"user_id": authenticated_user_id}
        ).fetchone()

        if not user_result:
            raise HTTPException(
                status_code=404,
                detail="User Not Found."
            )

        category_result = conn.execute(
            text("""
                SELECT category_id
                FROM categories
                WHERE LOWER(category_name) = LOWER(:category_name)
                LIMIT 1
            """),
            {"category_name": category_name}
        ).fetchone()

        if not category_result:
            conn.execute(
                text("""
                    INSERT INTO categories
                    (
                        category_name,
                        description
                    )
                    VALUES
                    (
                        :category_name,
                        :description
                    )
                """),
                {
                    "category_name": category_name,
                    "description": f"{category_name} assistance"
                }
            )

            category_result = conn.execute(
                text("""
                    SELECT category_id
                    FROM categories
                    WHERE LOWER(category_name) = LOWER(:category_name)
                    LIMIT 1
                """),
                {"category_name": category_name}
            ).fetchone()

        category_id = category_result.category_id

        location_result = conn.execute(
            text("""
                SELECT location_id
                FROM locations
                WHERE location_name = :location_name
                LIMIT 1
            """),
            {"location_name": location}
        ).fetchone()

        if not location_result:
            conn.execute(
                text("""
                    INSERT INTO locations
                    (
                        location_name,
                        barangay,
                        city,
                        province,
                        region
                    )
                    VALUES
                    (
                        :location_name,
                        :barangay,
                        :city,
                        :province,
                        :region
                    )
                """),
                {
                    "location_name": location,
                    "barangay": barangay,
                    "city": city,
                    "province": province,
                    "region": region
                }
            )

            location_result = conn.execute(
                text("""
                    SELECT location_id
                    FROM locations
                    WHERE location_name = :location_name
                    LIMIT 1
                """),
                {"location_name": location}
            ).fetchone()

        location_id = location_result.location_id

        result = conn.execute(
            text("""
                INSERT INTO assistance_requests
                (
                    user_id,
                    category_id,
                    location_id,
                    request_details,
                    priority_level,
                    status,
                    calamity_type,
                    specific_address,
                    requested_items_summary
                )
                VALUES
                (
                    :user_id,
                    :category_id,
                    :location_id,
                    :request_details,
                    :priority_level,
                    'pending',
                    :calamity_type,
                    :specific_address,
                    :requested_items_summary
                )
            """),
            {
                "user_id": authenticated_user_id,
                "category_id": category_id,
                "location_id": location_id,
                "request_details": request_details,
                "priority_level": database_priority,
                "calamity_type": data.calamity_type.strip(),
                "specific_address": data.specific_address.strip(),
                "requested_items_summary": data.requested_items_summary
            }
        )

        request_id = result.lastrowid

    from backend.audit import log_audit
    log_audit(customer, f"Customer {customer.get('full_name', '')} submitted Assistance Request #{request_id}")

    return {
        "message": "Request Created Successfully",
        "request_id": request_id,
        "user_id": authenticated_user_id,
        "category": category_name,
        "location": location,
        "priority": database_priority,
        "status": "pending"
    }


@router.put("/{request_id}/status")
def update_request_status(request_id: int, status: str, updated_by: Optional[int] = None, rejection_reason: str = None, priority_level: Optional[str] = None, admin_feedback: str = None, admin: dict = Depends(get_current_admin)):
    normalized_status = status.strip().lower()
    if normalized_status not in ALLOWED_REQUEST_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid request status. Allowed values: {', '.join(sorted(ALLOWED_REQUEST_STATUSES))}"
        )

    normalized_priority = None
    if priority_level is not None:
        normalized_priority = _normalize_priority(priority_level, allowed=ADMIN_ALLOWED_PRIORITIES)

    admin_user_id = admin["user_id"]

    with engine.begin() as conn:
        user_result = conn.execute(
            text("""
                SELECT user_id, status
                FROM assistance_requests
                WHERE request_id = :request_id
            """),
            {"request_id": request_id}
        ).fetchone()

        if not user_result:
            raise HTTPException(
                status_code=404,
                detail="Request Not Found"
            )

        if user_result.status.lower() == 'completed':
            raise HTTPException(status_code=403, detail="Forbidden: Completed requests are read-only")

        user_id = user_result.user_id

        update_clauses = ["status = :status", "rejection_reason = :rejection_reason"]
        if normalized_priority is not None:
            update_clauses.append("priority_level = :priority_level")
        if admin_feedback is not None:
            update_clauses.append("admin_feedback = :admin_feedback")
            
        update_query = f"""
            UPDATE assistance_requests
            SET {', '.join(update_clauses)}
            WHERE request_id = :request_id
        """
        
        params = {
            "status": normalized_status,
            "rejection_reason": rejection_reason,
            "request_id": request_id
        }
        if normalized_priority is not None:
            params["priority_level"] = normalized_priority
        if admin_feedback is not None:
            params["admin_feedback"] = admin_feedback

        conn.execute(text(update_query), params)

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
                "updated_by": admin_user_id,
                "status": normalized_status,
                "remarks": f"Status changed to {normalized_status}"
            }
        )

        conn.execute(
            text("""
                INSERT INTO notifications
                (
                    user_id,
                    title,
                    message
                )
                VALUES
                (
                    :user_id,
                    :title,
                    :message
                )
            """),
            {
                "user_id": user_id,
                "title": "Request Update",
                "message": f"Your request status is now {normalized_status}"
            }
        )

    from backend.audit import log_audit
    log_audit(admin, f"Admin {admin.get('full_name', '')} changed status of Request #{request_id} to {normalized_status}")

    return {
        "message": "Request Updated Successfully"
    }


@router.put("/{request_id}/accept_priority")
def accept_priority(request_id: int, user: dict = Depends(get_current_customer)):
    with engine.begin() as conn:
        req_result = conn.execute(
            text("SELECT user_id, status FROM assistance_requests WHERE request_id = :request_id"),
            {"request_id": request_id}
        ).fetchone()

        if not req_result:
            raise HTTPException(status_code=404, detail="Request Not Found")

        if req_result.user_id != user["user_id"]:
            raise HTTPException(status_code=403, detail="Forbidden: Not your request")

        if req_result.status.lower() != "awaiting_confirmation":
            raise HTTPException(status_code=400, detail="Request is not awaiting confirmation")

        conn.execute(
            text("""
                UPDATE assistance_requests
                SET status = 'processing'
                WHERE request_id = :request_id
            """),
            {"request_id": request_id}
        )

        conn.execute(
            text("""
                INSERT INTO request_status_history (request_id, updated_by, status, remarks)
                VALUES (:request_id, :updated_by, 'processing', 'Priority change accepted by user')
            """),
            {
                "request_id": request_id,
                "updated_by": user["user_id"]
            }
        )

    return {"message": "Priority accepted and request is processing"}

@router.put("/{request_id}/feedback")
def submit_feedback(request_id: int, feedback_rating: int, user_feedback: str, user: dict = Depends(get_current_customer)):
    if not (1 <= feedback_rating <= 5):
        raise HTTPException(status_code=400, detail="Rating must be between 1 and 5")
        
    with engine.begin() as conn:
        req_result = conn.execute(
            text("SELECT user_id, status, user_feedback FROM assistance_requests WHERE request_id = :request_id"),
            {"request_id": request_id}
        ).fetchone()

        if not req_result:
            raise HTTPException(status_code=404, detail="Request Not Found")

        if req_result.user_id != user["user_id"]:
            raise HTTPException(status_code=403, detail="Forbidden: Not your request")

        if req_result.status.lower() != "completed":
            raise HTTPException(status_code=400, detail="Feedback can only be submitted for completed requests")
            
        if req_result.user_feedback is not None:
            raise HTTPException(status_code=400, detail="Feedback has already been submitted for this request")

        conn.execute(
            text("""
                UPDATE assistance_requests
                SET user_feedback = :user_feedback,
                    feedback_rating = :feedback_rating
                WHERE request_id = :request_id
            """),
            {
                "request_id": request_id,
                "user_feedback": user_feedback,
                "feedback_rating": feedback_rating
            }
        )

    return {"message": "Feedback submitted successfully"}

@router.get("/user/{user_id}")
def get_user_requests(user_id: int, user: dict = Depends(get_current_user)):
    if user["role"] != "admin" and user["user_id"] != user_id:
        raise HTTPException(status_code=403, detail="Forbidden: Cannot view other users' requests")
        
    query = text("""
        SELECT
            ar.request_id,
            ar.user_id,
            ar.category_id,
            ar.location_id,
            ar.request_details,
            ar.priority_level,
            ar.status,
            ar.rejection_reason,
            ar.date_requested,
            c.category_name,
            l.location_name,
            CONCAT_WS(' ', u.first_name, u.last_name) AS full_name
        FROM assistance_requests ar
        LEFT JOIN categories c
            ON ar.category_id = c.category_id
        LEFT JOIN locations l
            ON ar.location_id = l.location_id
        LEFT JOIN users u
            ON ar.user_id = u.user_id
        WHERE ar.user_id = :user_id
        ORDER BY ar.request_id DESC
    """)

    with engine.connect() as conn:
        result = conn.execute(
            query,
            {"user_id": user_id}
        )

        requests = []

        for row in result:
            requests.append({
                "request_id": row.request_id,
                "user_id": row.user_id,
                "full_name": row.full_name,
                "category_id": row.category_id,
                "category_name": row.category_name,
                "location": row.location_name,
                "request_details": row.request_details,
                "priority_level": row.priority_level,
                "status": row.status,
                "rejection_reason": row.rejection_reason,
                "admin_feedback": getattr(row, 'admin_feedback', None),
                "user_feedback": getattr(row, 'user_feedback', None),
                "feedback_rating": getattr(row, 'feedback_rating', None),
                "requested_items_summary": getattr(row, 'requested_items_summary', None),
                "date_requested": str(row.date_requested)
            })

        return requests


@router.put("/{request_id}/cancel")
def cancel_request(request_id: int, reason: str = None, user: dict = Depends(get_current_user)):
    with engine.begin() as conn:
        req_result = conn.execute(
            text("SELECT user_id, status FROM assistance_requests WHERE request_id = :request_id"),
            {"request_id": request_id}
        ).fetchone()

        if not req_result:
            raise HTTPException(status_code=404, detail="Request Not Found")

        if req_result.user_id != user["user_id"] and user["role"] != "admin":
            raise HTTPException(status_code=403, detail="Forbidden: You can only cancel your own requests")

        if req_result.status.lower() != "pending":
            raise HTTPException(status_code=400, detail="Only pending requests can be cancelled")

        conn.execute(
            text("""
                UPDATE assistance_requests
                SET status = 'cancelled',
                    rejection_reason = :reason
                WHERE request_id = :request_id
            """),
            {"reason": reason, "request_id": request_id}
        )

        conn.execute(
            text("""
                INSERT INTO request_status_history (request_id, updated_by, status, remarks)
                VALUES (:request_id, :updated_by, 'cancelled', :remarks)
            """),
            {
                "request_id": request_id,
                "updated_by": user["user_id"],
                "remarks": f"Cancelled by user: {reason}"
            }
        )
        
    from backend.audit import log_audit
    log_audit(user, f"Customer {user.get('full_name', '')} canceled Request #{request_id}")

    return {"message": "Request cancelled successfully"}


@router.delete("/{request_id}")
def delete_request(request_id: int, admin: dict = Depends(get_current_admin)):
    with engine.begin() as conn:
        req_result = conn.execute(
            text("SELECT request_id, status FROM assistance_requests WHERE request_id = :request_id"),
            {"request_id": request_id}
        ).fetchone()

        if not req_result:
            raise HTTPException(status_code=404, detail="Request Not Found")

        if req_result.status and req_result.status.lower() in ["pending", "processing", "under_review", "awaiting_verification"]:
            raise HTTPException(status_code=403, detail="Forbidden: You must reject or complete the request before deleting it.")

        # Manual cleanup of related records to avoid FK constraints
        conn.execute(
            text("DELETE FROM distributions WHERE request_id = :request_id"),
            {"request_id": request_id}
        )
        conn.execute(
            text("DELETE FROM request_status_history WHERE request_id = :request_id"),
            {"request_id": request_id}
        )
        conn.execute(
            text("DELETE FROM assistance_requests WHERE request_id = :request_id"),
            {"request_id": request_id}
        )

    return {"message": "Request permanently deleted"}