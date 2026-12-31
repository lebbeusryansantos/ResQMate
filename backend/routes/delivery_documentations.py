import logging
import os
from typing import Optional

import cloudinary
import cloudinary.uploader
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from backend.audit import log_audit
from backend.database import engine
from backend.security import require_role

logger = logging.getLogger(__name__)

cloudinary.config(
    cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME"),
    api_key=os.getenv("CLOUDINARY_API_KEY"),
    api_secret=os.getenv("CLOUDINARY_API_SECRET")
)

MAX_FILE_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB
UPLOAD_READ_CHUNK_BYTES = 64 * 1024    # 64 KB
MIN_REMARKS_LENGTH = 30

ALLOWED_CONTENT_TYPES = {
    "image/jpeg": "image/jpeg",
    "image/jpg": "image/jpeg",
    "image/png": "image/png",
    "application/pdf": "application/pdf",
}

router = APIRouter(
    prefix="/delivery-documentations",
    tags=["Delivery Documentation"]
)


def _supports_row_locking(conn) -> bool:
    """Return True when the active SQL dialect supports SELECT ... FOR UPDATE."""
    return conn.dialect.name != "sqlite"


def _detect_file_mime_from_magic(file_bytes: bytes) -> Optional[str]:
    """Inspect leading magic bytes to identify supported JPG, PNG, or PDF files."""
    if file_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if file_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if file_bytes.startswith(b"%PDF-"):
        return "application/pdf"
    return None


async def _read_and_validate_upload(proof_file: UploadFile) -> bytes:
    """
    Read upload incrementally up to MAX_FILE_SIZE_BYTES + 1 bytes, reject empty/oversized
    uploads, and verify file signatures independently of filename or Content-Type.
    """
    chunks = bytearray()
    max_read_limit = MAX_FILE_SIZE_BYTES + 1

    while len(chunks) < max_read_limit:
        remaining = max_read_limit - len(chunks)
        chunk = await proof_file.read(min(UPLOAD_READ_CHUNK_BYTES, remaining))
        if not chunk:
            break
        chunks.extend(chunk)
        if len(chunks) > MAX_FILE_SIZE_BYTES:
            raise HTTPException(
                status_code=400,
                detail="File size exceeds 5MB limit."
            )

    file_bytes = bytes(chunks)
    if len(file_bytes) == 0:
        raise HTTPException(
            status_code=400,
            detail="Uploaded file is empty."
        )

    detected_mime = _detect_file_mime_from_magic(file_bytes)
    if detected_mime is None:
        raise HTTPException(
            status_code=400,
            detail="Invalid or unsupported file content. Only JPG, PNG, and PDF files are allowed."
        )

    raw_content_type = (proof_file.content_type or "").split(";", 1)[0].strip().lower()
    if raw_content_type:
        normalized_declared = ALLOWED_CONTENT_TYPES.get(raw_content_type)
        if normalized_declared is None or normalized_declared != detected_mime:
            raise HTTPException(
                status_code=400,
                detail="Uploaded file Content-Type does not match its actual file format."
            )

    return file_bytes


def _check_submission_eligibility(conn, request_id: int, staff_user_id: int, *, lock: bool = False) -> None:
    """Verify request exists, is in processing status, staff is assigned, and no active doc exists."""
    lock_clause = " FOR UPDATE" if (lock and _supports_row_locking(conn)) else ""

    request_result = conn.execute(
        text(
            f"SELECT request_id, status FROM assistance_requests "
            f"WHERE request_id = :request_id{lock_clause}"
        ),
        {"request_id": request_id},
    ).fetchone()

    if not request_result:
        raise HTTPException(status_code=404, detail="Request not found.")

    distribution_result = conn.execute(
        text("""
            SELECT distribution_id
            FROM distributions
            WHERE request_id = :request_id
            AND staff_id = :staff_id
        """),
        {"request_id": request_id, "staff_id": staff_user_id},
    ).fetchone()

    if not distribution_result:
        raise HTTPException(status_code=403, detail="You are not assigned to this request.")

    # Check active (non-rejected) documentation so already-submitted docs report a clear
    # duplicate error while historical rejected docs remain preserved and allow resubmission.
    active_existing = conn.execute(
        text("""
            SELECT documentation_id, status
            FROM delivery_documentations
            WHERE request_id = :request_id
              AND status IN ('pending_review', 'approved')
            LIMIT 1
        """),
        {"request_id": request_id},
    ).fetchone()

    if active_existing:
        raise HTTPException(status_code=400, detail="Documentation already submitted.")

    current_status = (request_result.status or "").strip().lower()
    if current_status != "processing":
        raise HTTPException(
            status_code=400,
            detail=f"Documentation can only be submitted for requests in 'processing' status (current: '{request_result.status}')."
        )


def _cleanup_cloudinary_asset(public_id: Optional[str], resource_type: Optional[str], request_id: int) -> None:
    """Best-effort cleanup of an uploaded Cloudinary asset when subsequent steps fail."""
    if not public_id:
        return
    try:
        destroy_kwargs = {}
        if resource_type:
            destroy_kwargs["resource_type"] = resource_type
        cloudinary.uploader.destroy(public_id, **destroy_kwargs)
    except Exception:
        logger.exception(
            "Failed to clean up orphaned Cloudinary asset public_id=%s for request_id=%s",
            public_id,
            request_id,
        )


def _precheck_submission_sync(request_id: int, staff_user_id: int) -> None:
    """Run short read-only pre-upload eligibility check inside a worker thread."""
    with engine.connect() as conn:
        _check_submission_eligibility(conn, request_id, staff_user_id, lock=False)


def _upload_to_cloudinary_sync(
    file_bytes: bytes,
    request_id: int,
) -> tuple[str, Optional[str], Optional[str]]:
    """
    Upload validated file bytes to Cloudinary inside a worker thread.
    If Cloudinary returns a public_id without a valid secure_url, attempt best-effort cleanup
    before raising a sanitized 502 error.
    """
    try:
        upload_result = cloudinary.uploader.upload(
            file_bytes,
            folder="resqmate/delivery-proofs",
            resource_type="auto",
        )
    except Exception:
        logger.exception("Cloudinary upload failed for request_id=%s", request_id)
        raise HTTPException(
            status_code=502,
            detail="Failed to upload delivery documentation. Please try again later.",
        )

    file_url = upload_result.get("secure_url") if isinstance(upload_result, dict) else None
    public_id = upload_result.get("public_id") if isinstance(upload_result, dict) else None
    uploaded_resource_type = upload_result.get("resource_type") if isinstance(upload_result, dict) else None

    if not isinstance(file_url, str) or not file_url.strip():
        logger.error("Cloudinary upload response missing valid secure_url for request_id=%s", request_id)
        _cleanup_cloudinary_asset(public_id, uploaded_resource_type, request_id)
        raise HTTPException(
            status_code=502,
            detail="Failed to upload delivery documentation. Please try again later.",
        )

    return file_url, public_id, uploaded_resource_type


def _persist_documentation_sync(
    request_id: int,
    staff_user_id: int,
    cleaned_remarks: str,
    file_url: str,
) -> None:
    """Persist documentation and transition request status atomically inside a worker thread."""
    with engine.begin() as conn:
        _check_submission_eligibility(conn, request_id, staff_user_id, lock=True)

        conn.execute(
            text("""
                INSERT INTO delivery_documentations
                (
                    request_id,
                    staff_id,
                    remarks,
                    file_path,
                    status
                )
                VALUES
                (
                    :request_id,
                    :staff_id,
                    :remarks,
                    :file_path,
                    'pending_review'
                )
            """),
            {
                "request_id": request_id,
                "staff_id": staff_user_id,
                "remarks": cleaned_remarks,
                "file_path": file_url,
            },
        )

        req_upd = conn.execute(
            text("""
                UPDATE assistance_requests
                SET status = 'awaiting_verification'
                WHERE request_id = :request_id
                  AND status = 'processing'
            """),
            {"request_id": request_id},
        )
        if req_upd.rowcount == 0:
            raise HTTPException(
                status_code=400,
                detail="Request is no longer in 'processing' status.",
            )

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
                    'awaiting_verification',
                    'Delivery documentation submitted by staff'
                )
            """),
            {
                "request_id": request_id,
                "updated_by": staff_user_id,
            },
        )


# ============================================================
# STAFF SUBMIT DOCUMENTATION
# ============================================================
@router.post("/submit")
async def submit_documentation(
    request_id: int = Form(...),
    remarks: str = Form(...),
    proof_file: UploadFile = File(...),
    staff: dict = Depends(require_role(["staff"]))
):
    cleaned_remarks = (remarks or "").strip()
    if not cleaned_remarks or len(cleaned_remarks) < MIN_REMARKS_LENGTH:
        raise HTTPException(
            status_code=400,
            detail="Remarks are required and must be at least 30 characters."
        )

    file_bytes = await _read_and_validate_upload(proof_file)

    # 1. Pre-upload eligibility check offloaded from asyncio event loop
    await run_in_threadpool(_precheck_submission_sync, request_id, staff["user_id"])

    # 2. Upload to Cloudinary OUTSIDE any open DB transaction and off the event loop
    file_url, public_id, uploaded_resource_type = await run_in_threadpool(
        _upload_to_cloudinary_sync,
        file_bytes,
        request_id,
    )

    # 3. Persist documentation atomically in a worker thread; clean up Cloudinary on failure
    try:
        await run_in_threadpool(
            _persist_documentation_sync,
            request_id,
            staff["user_id"],
            cleaned_remarks,
            file_url,
        )
    except HTTPException:
        await run_in_threadpool(_cleanup_cloudinary_asset, public_id, uploaded_resource_type, request_id)
        raise
    except Exception:
        logger.exception("Database persistence failed after Cloudinary upload for request_id=%s", request_id)
        await run_in_threadpool(_cleanup_cloudinary_asset, public_id, uploaded_resource_type, request_id)
        raise HTTPException(
            status_code=500,
            detail="Failed to save delivery documentation."
        )

    await run_in_threadpool(log_audit, staff, f"Staff uploaded delivery proof for Request #{request_id}")

    return {
        "message": "Documentation submitted successfully.",
        "request_id": request_id,
        "file_url": file_url
    }


# ============================================================
# ADMIN VIEW DOCUMENTATIONS
# ============================================================
@router.get("/")
def get_documentations(
    admin: dict = Depends(require_role(["admin"]))
):

    query = text("""
        SELECT
            dd.documentation_id,
            dd.request_id,
            dd.staff_id,
            dd.remarks,
            dd.file_path,
            dd.status,
            dd.submitted_at,

            CONCAT_WS(
                ' ',
                u.first_name,
                u.last_name
            ) AS staff_name

        FROM delivery_documentations dd

        LEFT JOIN users u
            ON dd.staff_id = u.user_id

        ORDER BY dd.documentation_id DESC
    """)

    with engine.connect() as conn:

        result = conn.execute(query)

        data = []

        for row in result:
            data.append({
                "documentation_id": row.documentation_id,
                "request_id": row.request_id,
                "staff_id": row.staff_id,
                "staff_name": row.staff_name,
                "remarks": row.remarks,
                "file_path": row.file_path,
                "status": row.status,
                "submitted_at": str(row.submitted_at)
            })

        return data


# ============================================================
# ADMIN APPROVE
# ============================================================
@router.put("/{documentation_id}/approve")
def approve_documentation(
    documentation_id: int,
    admin: dict = Depends(require_role(["admin"]))
):
    with engine.begin() as conn:
        lock_clause = " FOR UPDATE" if _supports_row_locking(conn) else ""
        documentation = conn.execute(
            text(
                f"SELECT documentation_id, request_id, status "
                f"FROM delivery_documentations "
                f"WHERE documentation_id = :documentation_id{lock_clause}"
            ),
            {"documentation_id": documentation_id},
        ).fetchone()

        if not documentation:
            raise HTTPException(
                status_code=404,
                detail="Documentation not found."
            )

        if (documentation.status or "").strip().lower() != "pending_review":
            raise HTTPException(
                status_code=400,
                detail=f"Only pending_review documentation can be approved (current: '{documentation.status}')."
            )

        parent_request = conn.execute(
            text(
                f"SELECT request_id, status FROM assistance_requests "
                f"WHERE request_id = :request_id{lock_clause}"
            ),
            {"request_id": documentation.request_id},
        ).fetchone()

        if not parent_request:
            raise HTTPException(
                status_code=400,
                detail="Associated request was not found."
            )

        if (parent_request.status or "").strip().lower() != "awaiting_verification":
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Cannot approve documentation because request status is "
                    f"'{parent_request.status}' instead of 'awaiting_verification'."
                ),
            )

        upd = conn.execute(
            text("""
                UPDATE delivery_documentations
                SET
                    status = 'approved',
                    reviewed_at = CURRENT_TIMESTAMP,
                    reviewed_by = :reviewed_by
                WHERE documentation_id = :documentation_id
                  AND status = 'pending_review'
            """),
            {
                "documentation_id": documentation_id,
                "reviewed_by": admin["user_id"]
            }
        )
        if upd.rowcount == 0:
            raise HTTPException(
                status_code=400,
                detail="Documentation is no longer pending review."
            )

        req_upd = conn.execute(
            text("""
                UPDATE assistance_requests
                SET status = 'completed'
                WHERE request_id = :request_id
                  AND status = 'awaiting_verification'
            """),
            {"request_id": documentation.request_id}
        )
        if req_upd.rowcount == 0:
            raise HTTPException(
                status_code=400,
                detail="Associated request is no longer awaiting verification."
            )

    log_audit(
        admin,
        f"Admin approved delivery documentation #{documentation_id} for request #{documentation.request_id}"
    )

    return {
        "message": "Request completed successfully."
    }


# ============================================================
# ADMIN REJECT
# ============================================================
@router.put("/{documentation_id}/reject")
def reject_documentation(
    documentation_id: int,
    admin: dict = Depends(require_role(["admin"]))
):
    with engine.begin() as conn:
        lock_clause = " FOR UPDATE" if _supports_row_locking(conn) else ""
        documentation = conn.execute(
            text(
                f"SELECT documentation_id, request_id, status "
                f"FROM delivery_documentations "
                f"WHERE documentation_id = :documentation_id{lock_clause}"
            ),
            {"documentation_id": documentation_id},
        ).fetchone()

        if not documentation:
            raise HTTPException(
                status_code=404,
                detail="Documentation not found."
            )

        if (documentation.status or "").strip().lower() != "pending_review":
            raise HTTPException(
                status_code=400,
                detail=f"Only pending_review documentation can be rejected (current: '{documentation.status}')."
            )

        parent_request = conn.execute(
            text(
                f"SELECT request_id, status FROM assistance_requests "
                f"WHERE request_id = :request_id{lock_clause}"
            ),
            {"request_id": documentation.request_id},
        ).fetchone()

        if not parent_request:
            raise HTTPException(
                status_code=400,
                detail="Associated request was not found."
            )

        if (parent_request.status or "").strip().lower() != "awaiting_verification":
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Cannot reject documentation because request status is "
                    f"'{parent_request.status}' instead of 'awaiting_verification'."
                ),
            )

        upd = conn.execute(
            text("""
                UPDATE delivery_documentations
                SET
                    status = 'rejected',
                    reviewed_at = CURRENT_TIMESTAMP,
                    reviewed_by = :reviewed_by
                WHERE documentation_id = :documentation_id
                  AND status = 'pending_review'
            """),
            {
                "documentation_id": documentation_id,
                "reviewed_by": admin["user_id"]
            }
        )
        if upd.rowcount == 0:
            raise HTTPException(
                status_code=400,
                detail="Documentation is no longer pending review."
            )

        req_upd = conn.execute(
            text("""
                UPDATE assistance_requests
                SET status = 'processing'
                WHERE request_id = :request_id
                  AND status = 'awaiting_verification'
            """),
            {"request_id": documentation.request_id}
        )
        if req_upd.rowcount == 0:
            raise HTTPException(
                status_code=400,
                detail="Associated request is no longer awaiting verification."
            )

    log_audit(
        admin,
        f"Admin rejected delivery documentation #{documentation_id} for request #{documentation.request_id}"
    )

    return {
        "message": "Documentation rejected and returned to staff."
    }