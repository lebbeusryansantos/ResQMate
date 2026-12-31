import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text

from backend.audit import log_audit
from backend.database import engine
from backend.security import get_current_admin, require_role

logger = logging.getLogger(__name__)

router = APIRouter()

ELIGIBLE_DISTRIBUTION_REQUEST_STATUSES = {
    "pending",
    "awaiting_confirmation",
    "processing",
}


def _supports_row_locking(conn) -> bool:
    """Return True when the active SQL dialect supports SELECT ... FOR UPDATE."""
    return conn.dialect.name != "sqlite"


def _lock_resources_in_order(conn, resource_ids: list[int]) -> dict:
    """Fetch (and lock on MySQL/InnoDB) resources in deterministic ascending ID order to avoid deadlocks."""
    lock_clause = " FOR UPDATE" if _supports_row_locking(conn) else ""
    locked = {}
    for rid in sorted(set(resource_ids)):
        row = conn.execute(
            text(
                f"SELECT resource_id, quantity_available, max_stock "
                f"FROM resources WHERE resource_id = :rid{lock_clause}"
            ),
            {"rid": rid},
        ).fetchone()
        if row is not None:
            locked[rid] = row
    return locked


def _validate_request_for_distribution(conn, request_id: int):
    """Ensure the referenced request exists and is in an eligible non-terminal status."""
    lock_clause = " FOR UPDATE" if _supports_row_locking(conn) else ""
    req = conn.execute(
        text(f"SELECT request_id, user_id, status FROM assistance_requests WHERE request_id = :rid{lock_clause}"),
        {"rid": request_id},
    ).fetchone()
    if not req:
        raise HTTPException(status_code=404, detail="Request not found")

    status_normalized = (req.status or "").strip().lower()
    if status_normalized not in ELIGIBLE_DISTRIBUTION_REQUEST_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot assign distribution to request with status '{req.status}'."
        )
    return req


def _validate_staff_member(conn, staff_id: int):
    """Ensure the referenced staff user exists and holds the 'staff' role."""
    staff_row = conn.execute(
        text("SELECT user_id, role FROM users WHERE user_id = :sid"),
        {"sid": staff_id},
    ).fetchone()
    if not staff_row:
        raise HTTPException(status_code=404, detail="Staff member not found")
    if (staff_row.role or "").strip().lower() != "staff":
        raise HTTPException(status_code=400, detail="Assigned user must have the staff role.")
    return staff_row


def _restore_resource_stock(conn, resource_id: int, restore_qty: int) -> Optional[str]:
    """
    Restore inventory to a resource without silently discarding stock.
    If restored stock exceeds max_stock (for example after max_stock was lowered),
    preserve full inventory and return a warning message.
    """
    conn.execute(
        text("UPDATE resources SET quantity_available = quantity_available + :qty WHERE resource_id = :rid"),
        {"qty": restore_qty, "rid": resource_id},
    )
    updated = conn.execute(
        text("SELECT quantity_available, max_stock FROM resources WHERE resource_id = :rid"),
        {"rid": resource_id},
    ).fetchone()
    if updated and updated.max_stock is not None and updated.quantity_available > updated.max_stock:
        logger.warning(
            "Restored stock for resource_id=%s exceeds max_stock (%s > %s); full inventory preserved.",
            resource_id,
            updated.quantity_available,
            updated.max_stock,
        )
        return (
            f"Restored inventory for resource #{resource_id} ({updated.quantity_available}) "
            f"exceeds configured max_stock ({updated.max_stock}); full inventory was preserved."
        )
    return None


# GET ALL DISTRIBUTIONS
@router.get("/")
def get_distributions(user: dict = Depends(require_role(["admin", "staff"]))):

    base_select = """
        SELECT
            d.distribution_id,
            d.request_id,
            d.resource_id,
            r.resource_name,
            d.staff_id,
            CONCAT_WS(' ', u.first_name, u.last_name) AS staff_name,
            d.quantity_given,
            d.distribution_date,
            ar.status AS request_status

        FROM distributions d

        LEFT JOIN resources r
            ON d.resource_id = r.resource_id

        LEFT JOIN users u
            ON d.staff_id = u.user_id

        LEFT JOIN assistance_requests ar
            ON d.request_id = ar.request_id
    """

    params = {}
    if user["role"] == "staff":
        query = text(base_select + " WHERE d.staff_id = :staff_id ORDER BY d.distribution_id DESC")
        params["staff_id"] = user["user_id"]
    else:
        query = text(base_select + " ORDER BY d.distribution_id DESC")

    with engine.connect() as conn:

        result = conn.execute(query, params)

        distributions = []
        for row in result:
            distributions.append({
                "distribution_id": row.distribution_id,
                "request_id": row.request_id,
                "resource_id": row.resource_id,
                "resource_name": row.resource_name,
                "staff_id": row.staff_id,
                "staff_name": row.staff_name,
                "quantity_given": row.quantity_given,
                "distribution_date": str(row.distribution_date) if row.distribution_date else None,
                "request_status": row.request_status
            })

        return distributions


# CREATE DISTRIBUTION
@router.post("/create")
def create_distribution(
    request_id: int,
    resource_id: int,
    staff_id: int,
    quantity_given: int,
    admin: dict = Depends(get_current_admin),
):

    if quantity_given <= 0:
        raise HTTPException(status_code=400, detail="Quantity given must be greater than 0")

    with engine.begin() as conn:
        requester = _validate_request_for_distribution(conn, request_id)
        _validate_staff_member(conn, staff_id)

        locked_resources = _lock_resources_in_order(conn, [resource_id])
        resource = locked_resources.get(resource_id)
        if not resource:
            raise HTTPException(status_code=404, detail="Resource not found")

        if resource.quantity_available < quantity_given:
            raise HTTPException(status_code=400, detail="Insufficient resource quantity")

        # Deduct from resource stock atomically
        res = conn.execute(
            text(
                "UPDATE resources "
                "SET quantity_available = quantity_available - :qty "
                "WHERE resource_id = :rid AND quantity_available >= :qty"
            ),
            {"qty": quantity_given, "rid": resource_id},
        )
        if res.rowcount == 0:
            raise HTTPException(status_code=400, detail="Insufficient resource quantity due to concurrent update.")

        # Insert distribution
        conn.execute(
            text("""
                INSERT INTO distributions (request_id, resource_id, staff_id, quantity_given)
                VALUES (:request_id, :resource_id, :staff_id, :quantity_given)
            """),
            {
                "request_id":     request_id,
                "resource_id":    resource_id,
                "staff_id":       staff_id,
                "quantity_given": quantity_given
            }
        )

        # Move request to "processing"
        conn.execute(
            text("UPDATE assistance_requests SET status = 'processing' WHERE request_id = :rid"),
            {"rid": request_id}
        )

        # Notify the customer
        conn.execute(
            text("""
                INSERT INTO notifications (user_id, title, message)
                VALUES (:uid, 'Request Processing', 'Your request is now being processed and resources have been assigned.')
            """),
            {"uid": requester.user_id}
        )

    log_audit(
        admin,
        f"Admin processed distribution for Request #{request_id} "
        f"(resource #{resource_id}, qty: {quantity_given}, staff #{staff_id})",
    )
    return {"message": "Distribution created successfully"}


# UPDATE DISTRIBUTION
@router.put("/{distribution_id}")
def update_distribution(
    distribution_id: int,
    request_id: int,
    resource_id: int,
    staff_id: int,
    quantity_given: int,
    admin: dict = Depends(get_current_admin),
):

    if quantity_given <= 0:
        raise HTTPException(status_code=400, detail="Quantity given must be greater than 0")

    stock_warning: Optional[str] = None

    with engine.begin() as conn:
        lock_clause = " FOR UPDATE" if _supports_row_locking(conn) else ""

        old = conn.execute(
            text(
                f"SELECT distribution_id, request_id, resource_id, staff_id, quantity_given "
                f"FROM distributions WHERE distribution_id = :did{lock_clause}"
            ),
            {"did": distribution_id},
        ).fetchone()

        if not old:
            raise HTTPException(status_code=404, detail="Distribution not found")

        # Lock and validate involved request rows in deterministic ascending ID order to avoid deadlocks
        for rid in sorted({old.request_id, request_id}):
            _validate_request_for_distribution(conn, rid)
        _validate_staff_member(conn, staff_id)

        # Lock involved resources in deterministic ascending ID order
        locked_resources = _lock_resources_in_order(conn, [old.resource_id, resource_id])
        if resource_id not in locked_resources:
            raise HTTPException(status_code=404, detail="Resource not found")

        if old.resource_id == resource_id:
            delta = quantity_given - old.quantity_given
            if delta > 0:
                deduct_res = conn.execute(
                    text(
                        "UPDATE resources "
                        "SET quantity_available = quantity_available - :delta "
                        "WHERE resource_id = :rid AND quantity_available >= :delta"
                    ),
                    {"delta": delta, "rid": resource_id},
                )
                if deduct_res.rowcount == 0:
                    raise HTTPException(status_code=400, detail="Insufficient resource quantity for update")
            elif delta < 0:
                stock_warning = _restore_resource_stock(conn, resource_id, -delta)
        else:
            # Deduct from new resource atomically before restoring old resource
            deduct_res = conn.execute(
                text(
                    "UPDATE resources "
                    "SET quantity_available = quantity_available - :qty "
                    "WHERE resource_id = :rid AND quantity_available >= :qty"
                ),
                {"qty": quantity_given, "rid": resource_id},
            )
            if deduct_res.rowcount == 0:
                raise HTTPException(status_code=400, detail="Insufficient resource quantity for update")

            if old.resource_id in locked_resources:
                stock_warning = _restore_resource_stock(conn, old.resource_id, old.quantity_given)

        # Update distribution record
        conn.execute(
            text("""
                UPDATE distributions
                SET request_id = :request_id, resource_id = :resource_id,
                    staff_id = :staff_id, quantity_given = :quantity_given
                WHERE distribution_id = :did
            """),
            {
                "did":            distribution_id,
                "request_id":     request_id,
                "resource_id":    resource_id,
                "staff_id":       staff_id,
                "quantity_given": quantity_given
            }
        )

    log_audit(
        admin,
        f"Admin updated distribution #{distribution_id} "
        f"(request #{request_id}, resource #{resource_id}, qty: {quantity_given}, staff #{staff_id})",
    )

    response = {"message": "Distribution updated successfully"}
    if stock_warning:
        response["warning"] = stock_warning
    return response


# DELETE DISTRIBUTION
@router.delete("/{distribution_id}")
def delete_distribution(distribution_id: int, admin: dict = Depends(get_current_admin)):

    stock_warning: Optional[str] = None

    with engine.begin() as conn:
        lock_clause = " FOR UPDATE" if _supports_row_locking(conn) else ""

        distribution = conn.execute(
            text(
                f"SELECT distribution_id, request_id, resource_id, quantity_given "
                f"FROM distributions WHERE distribution_id = :did{lock_clause}"
            ),
            {"did": distribution_id},
        ).fetchone()

        if not distribution:
            raise HTTPException(status_code=404, detail="Distribution not found")

        # Lock parent request inside the same transaction and block deleting completed/verifying deliveries
        parent_request = conn.execute(
            text(
                f"SELECT request_id, status FROM assistance_requests "
                f"WHERE request_id = :rid{lock_clause}"
            ),
            {"rid": distribution.request_id},
        ).fetchone()

        if not parent_request:
            raise HTTPException(
                status_code=400,
                detail="Cannot delete distribution because its parent request was not found."
            )

        parent_status = (parent_request.status or "").strip().lower()
        if parent_status in ("completed", "awaiting_verification"):
            raise HTTPException(
                status_code=400,
                detail=f"Cannot delete distribution for a request with status '{parent_request.status}'."
            )

        # Delete distribution first and restore stock ONLY if this transaction deleted the row
        delete_res = conn.execute(
            text("DELETE FROM distributions WHERE distribution_id = :did"),
            {"did": distribution_id},
        )
        if delete_res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Distribution not found")

        locked_resources = _lock_resources_in_order(conn, [distribution.resource_id])
        if distribution.resource_id in locked_resources:
            stock_warning = _restore_resource_stock(
                conn,
                distribution.resource_id,
                distribution.quantity_given,
            )

    log_audit(
        admin,
        f"Admin deleted distribution #{distribution_id} for Request #{distribution.request_id} "
        f"(restored qty: {distribution.quantity_given} to resource #{distribution.resource_id})",
    )

    response = {
        "message": "Distribution deleted successfully",
        "quantity_restored": distribution.quantity_given,
    }
    if stock_warning:
        response["warning"] = stock_warning
    return response

