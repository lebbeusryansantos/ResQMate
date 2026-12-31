import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from backend.audit import log_audit
from backend.database import engine
from backend.security import get_current_admin, require_role

logger = logging.getLogger(__name__)

router = APIRouter()


def _validate_resource_inputs(
    resource_name: str,
    category: str,
    quantity_available: int,
    max_stock: int,
    unit: str,
    location: str,
) -> tuple[str, str, str, str]:
    """Validate resource stock invariants and normalize text fields."""
    cleaned_name = (resource_name or "").strip()
    if not cleaned_name:
        raise HTTPException(status_code=400, detail="Resource name is required.")

    if max_stock < 1:
        raise HTTPException(status_code=400, detail="Maximum stock must be at least 1.")

    if quantity_available < 0:
        raise HTTPException(status_code=400, detail="Available quantity cannot be negative.")

    if quantity_available > max_stock:
        raise HTTPException(
            status_code=400,
            detail="Available quantity cannot exceed maximum stock."
        )

    cleaned_category = (category or "").strip() or "Other"
    cleaned_unit = (unit or "").strip() or "units"
    cleaned_location = (location or "").strip()
    return cleaned_name, cleaned_category, cleaned_unit, cleaned_location


# GET ALL RESOURCES
@router.get("/")
def get_resources(user: dict = Depends(require_role(["admin", "staff"]))):

    with engine.connect() as conn:

        result = conn.execute(
            text("SELECT * FROM resources ORDER BY resource_id DESC")
        )

        resources = []

        for row in result:

            qty = row.quantity_available
            max_stock = row.max_stock

            threshold = max_stock * 0.30

            if qty <= 0:
                status = "Depleted"
            elif qty <= threshold:
                status = "Low Stock"
            else:
                status = "Available"

            resources.append({
                "resource_id": row.resource_id,
                "resource_name": row.resource_name,
                "category": row.category,
                "quantity_available": qty,
                "max_stock": max_stock,
                "unit": row.unit,
                "location": row.location,
                "status": status,
                "last_updated": str(row.last_updated)
            })

        return resources


# CREATE RESOURCE
@router.post("/create")
def create_resource(
    resource_name: str,
    admin: dict = Depends(get_current_admin),
    category: str = "Other",
    quantity_available: int = 0,
    max_stock: int = 100,
    unit: str = "units",
    location: str = ""
):
    cleaned_name, cleaned_category, cleaned_unit, cleaned_location = _validate_resource_inputs(
        resource_name=resource_name,
        category=category,
        quantity_available=quantity_available,
        max_stock=max_stock,
        unit=unit,
        location=location,
    )

    with engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO resources
                (
                    resource_name,
                    category,
                    quantity_available,
                    max_stock,
                    unit,
                    location
                )
                VALUES
                (
                    :resource_name,
                    :category,
                    :quantity_available,
                    :max_stock,
                    :unit,
                    :location
                )
            """),
            {
                "resource_name":      cleaned_name,
                "category":           cleaned_category,
                "quantity_available": quantity_available,
                "max_stock":          max_stock,
                "unit":               cleaned_unit,
                "location":           cleaned_location
            }
        )

    log_audit(admin, f"Admin added resource '{cleaned_name}' (qty: {quantity_available}, max: {max_stock})")

    return {"message": "Resource added successfully"}


# UPDATE RESOURCE
@router.put("/{resource_id}")
def update_resource(
    resource_id: int,
    resource_name: str,
    category: str,
    quantity_available: int,
    max_stock: int,
    unit: str,
    location: str = "",
    admin: dict = Depends(get_current_admin)
):
    cleaned_name, cleaned_category, cleaned_unit, cleaned_location = _validate_resource_inputs(
        resource_name=resource_name,
        category=category,
        quantity_available=quantity_available,
        max_stock=max_stock,
        unit=unit,
        location=location,
    )

    with engine.begin() as conn:

        result = conn.execute(
            text("""
                UPDATE resources
                SET
                    resource_name      = :resource_name,
                    category           = :category,
                    quantity_available = :quantity_available,
                    max_stock          = :max_stock,
                    unit               = :unit,
                    location           = :location
                WHERE resource_id = :resource_id
            """),
            {
                "resource_id":        resource_id,
                "resource_name":      cleaned_name,
                "category":           cleaned_category,
                "quantity_available": quantity_available,
                "max_stock":          max_stock,
                "unit":               cleaned_unit,
                "location":           cleaned_location
            }
        )

        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Resource not found")

    log_audit(admin, f"Edited inventory resource ID #{resource_id}")
    return {"message": "Resource updated successfully"}


# DELETE RESOURCE
@router.delete("/{resource_id}")
def delete_resource(resource_id: int, admin: dict = Depends(get_current_admin)):
    try:
        with engine.begin() as conn:
            lock_clause = " FOR UPDATE" if conn.dialect.name != "sqlite" else ""
            target = conn.execute(
                text(f"SELECT resource_id, resource_name FROM resources WHERE resource_id = :resource_id{lock_clause}"),
                {"resource_id": resource_id}
            ).fetchone()

            if not target:
                raise HTTPException(status_code=404, detail="Resource not found")

            referenced = conn.execute(
                text("SELECT 1 FROM distributions WHERE resource_id = :resource_id LIMIT 1"),
                {"resource_id": resource_id}
            ).fetchone()

            if referenced:
                raise HTTPException(
                    status_code=409,
                    detail="Cannot delete resource because it is referenced by existing distributions."
                )

            conn.execute(
                text("DELETE FROM resources WHERE resource_id = :resource_id"),
                {"resource_id": resource_id}
            )
    except HTTPException:
        raise
    except IntegrityError:
        logger.warning("Cannot delete resource_id=%s due to related distribution records", resource_id)
        raise HTTPException(
            status_code=409,
            detail="Cannot delete resource because it is referenced by existing distributions."
        )
    except Exception:
        logger.exception("Unexpected error deleting resource_id=%s", resource_id)
        raise HTTPException(status_code=500, detail="Failed to delete resource.")

    log_audit(admin, f"Admin deleted inventory resource ID #{resource_id} ({target.resource_name})")
    return {"message": "Resource deleted successfully"}

