"""
Isolated security & workflow regression tests for P1-03B-02
(Delivery Documentation Integrity).

Mocks all Cloudinary upload/destroy calls and uses an isolated temporary SQLite DB
with PRAGMA foreign_keys=ON. Live Aiven MySQL schema compatibility (e.g., checking
for any pre-existing UNIQUE(request_id) index) remains a staging verification item.
"""

import logging
import os
import shutil
import tempfile
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

# Configure isolated test environment BEFORE importing backend modules
_TEST_TMP_DIR = tempfile.mkdtemp(prefix="resqmate_p1_03b_doc_test_")
_TEST_DB_PATH = os.path.join(_TEST_TMP_DIR, "test_resqmate_p1_03b_doc.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_PATH}"
os.environ["JWT_SECRET"] = "p1-03b-delivery-isolated-test-jwt-secret-at-least-32-bytes"

from backend.database import Base, engine  # noqa: E402
from backend.main import app  # noqa: E402
from backend.routes.delivery_documentations import MAX_FILE_SIZE_BYTES  # noqa: E402
from backend.routes.users import pwd_context  # noqa: E402

assert str(engine.url).startswith("sqlite:///") and _TEST_TMP_DIR in str(engine.url), (
    f"Refusing to run tests against non-isolated database: {engine.url}"
)

VALID_REMARKS = "Delivered complete food and water packs directly to household representative."
VALID_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
VALID_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
VALID_PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"


def _enable_sqlite_fk(dbapi_conn, _connection_record):
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


event.listen(engine, "connect", _enable_sqlite_fk)
engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def cleanup_temp_dir():
    yield
    event.remove(engine, "connect", _enable_sqlite_fk)
    engine.dispose()
    shutil.rmtree(_TEST_TMP_DIR, ignore_errors=True)


@pytest.fixture(autouse=True)
def reset_database():
    with engine.begin() as conn:
        conn.execute(text("PRAGMA foreign_keys=OFF"))
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    engine.dispose()
    yield


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _seed_and_login(
    client: TestClient,
    *,
    first_name: str,
    last_name: str,
    email: str,
    password: str,
    role: str,
    phone_number: str,
) -> dict:
    hashed = pwd_context.hash(password)
    with engine.begin() as conn:
        res = conn.execute(
            text(
                """
                INSERT INTO users (first_name, last_name, email, password, role, phone_number, dob)
                VALUES (:first_name, :last_name, :email, :password, :role, :phone_number, '1995-01-01')
                """
            ),
            {
                "first_name": first_name,
                "last_name": last_name,
                "email": email,
                "password": hashed,
                "role": role,
                "phone_number": phone_number,
            },
        )
        user_id = res.lastrowid

    login_res = client.post("/users/login", json={"email": email, "password": password})
    assert login_res.status_code == 200
    token = login_res.json()["token"]
    return {
        "user_id": user_id,
        "token": token,
        "headers": {"Authorization": f"Bearer {token}"},
    }


def _setup_assigned_processing_request(client: TestClient):
    admin = _seed_and_login(
        client,
        first_name="Admin",
        last_name="Reviewer",
        email="admin@example.com",
        password="AdminPassword123!",
        role="admin",
        phone_number="09170000401",
    )
    staff_a = _seed_and_login(
        client,
        first_name="Staff",
        last_name="Assigned",
        email="staffa@example.com",
        password="StaffPassword123!",
        role="staff",
        phone_number="09170000402",
    )
    staff_b = _seed_and_login(
        client,
        first_name="Staff",
        last_name="Other",
        email="staffb@example.com",
        password="StaffPassword123!",
        role="staff",
        phone_number="09170000403",
    )
    customer = _seed_and_login(
        client,
        first_name="Resident",
        last_name="User",
        email="resident@example.com",
        password="UserPassword123!",
        role="community_user",
        phone_number="09170000404",
    )

    req_id = client.post(
        "/requests/create",
        json={
            "assistance_type": "Food",
            "barangay": "Brgy. Tres",
            "city": "Marikina City",
            "province": "Metro Manila",
            "region": "NCR",
            "request_details": "Urgent food relief needed after heavy flooding in our street.",
            "priority": "High",
            "calamity_type": "Flood",
            "specific_address": "10 Main St.",
            "requested_items_summary": "Food: 3 packs",
        },
        headers=customer["headers"],
    ).json()["request_id"]

    assert (
        client.post(
            "/resources/create",
            params={
                "resource_name": "Relief Packs",
                "category": "Food",
                "quantity_available": 20,
                "max_stock": 50,
                "unit": "pack",
                "location": "Marikina Depot",
            },
            headers=admin["headers"],
        ).status_code
        == 200
    )
    with engine.connect() as conn:
        res_id = conn.execute(text("SELECT resource_id FROM resources ORDER BY resource_id DESC LIMIT 1")).scalar()

    assert (
        client.post(
            "/distributions/create",
            params={
                "request_id": req_id,
                "resource_id": res_id,
                "staff_id": staff_a["user_id"],
                "quantity_given": 3,
            },
            headers=admin["headers"],
        ).status_code
        == 200
    )

    return admin, staff_a, staff_b, customer, req_id


def _fake_cloudinary_upload(public_id="resqmate/delivery-proofs/proof_1", resource_type="image"):
    return {
        "secure_url": f"https://res.cloudinary.com/demo/{resource_type}/upload/{public_id}.jpg",
        "public_id": public_id,
        "resource_type": resource_type,
    }


@pytest.mark.parametrize(
    "filename,content,content_type",
    [
        ("proof.jpg", VALID_JPEG, "image/jpeg"),
        ("proof_alias.jpg", VALID_JPEG, "image/jpg"),
        ("proof.png", VALID_PNG, "image/png"),
        ("proof.pdf", VALID_PDF, "application/pdf"),
    ],
)
def test_valid_jpeg_png_pdf_uploads_succeed(client, filename, content, content_type):
    _, staff_a, _, _, req_id = _setup_assigned_processing_request(client)

    with patch(
        "backend.routes.delivery_documentations.cloudinary.uploader.upload",
        return_value=_fake_cloudinary_upload(),
    ) as mock_upload:
        res = client.post(
            "/delivery-documentations/submit",
            data={"request_id": str(req_id), "remarks": VALID_REMARKS},
            files={"proof_file": (filename, content, content_type)},
            headers=staff_a["headers"],
        )

    assert res.status_code == 200
    body = res.json()
    assert body["request_id"] == req_id
    assert body["file_url"].startswith("https://res.cloudinary.com/")
    mock_upload.assert_called_once()

    with engine.connect() as conn:
        req_status = conn.execute(
            text("SELECT status FROM assistance_requests WHERE request_id = :rid"),
            {"rid": req_id},
        ).scalar()
        doc_status = conn.execute(
            text("SELECT status FROM delivery_documentations WHERE request_id = :rid"),
            {"rid": req_id},
        ).scalar()
    assert req_status == "awaiting_verification"
    assert doc_status == "pending_review"


@pytest.mark.parametrize(
    "filename,content,content_type",
    [
        ("spoof.jpg", b"<script>alert(1)</script>", "image/jpeg"),       # MIME spoofed HTML
        ("spoof.png", b"NOT_A_PNG_FILE_CONTENT", "image/png"),           # Invalid PNG magic
        ("spoof.pdf", b"Plain text masquerading as PDF", "application/pdf"),
        ("mismatch.pdf", VALID_JPEG, "application/pdf"),                 # Content-Type vs magic mismatch
        ("mismatch.jpg", VALID_PNG, "image/jpeg"),                       # Content-Type vs magic mismatch
        ("bad_mime.jpg", VALID_JPEG, "text/html"),                       # Disallowed Content-Type
        ("empty.jpg", b"", "image/jpeg"),                                # 0-byte empty file
    ],
)
def test_invalid_signatures_mime_spoofing_and_empty_files_rejected(client, filename, content, content_type):
    _, staff_a, _, _, req_id = _setup_assigned_processing_request(client)

    with patch("backend.routes.delivery_documentations.cloudinary.uploader.upload") as mock_upload:
        res = client.post(
            "/delivery-documentations/submit",
            data={"request_id": str(req_id), "remarks": VALID_REMARKS},
            files={"proof_file": (filename, content, content_type)},
            headers=staff_a["headers"],
        )

    assert res.status_code == 400
    mock_upload.assert_not_called()


def test_file_size_boundary_exact_5mb_accepted_and_over_5mb_rejected(client):
    _, staff_a, _, _, req_id = _setup_assigned_processing_request(client)

    # 5MB + 1 byte -> rejected without calling Cloudinary
    over_5mb = VALID_JPEG + (b"\x00" * (MAX_FILE_SIZE_BYTES + 1 - len(VALID_JPEG)))
    assert len(over_5mb) == MAX_FILE_SIZE_BYTES + 1
    with patch("backend.routes.delivery_documentations.cloudinary.uploader.upload") as mock_upload:
        too_big = client.post(
            "/delivery-documentations/submit",
            data={"request_id": str(req_id), "remarks": VALID_REMARKS},
            files={"proof_file": ("big.jpg", over_5mb, "image/jpeg")},
            headers=staff_a["headers"],
        )
    assert too_big.status_code == 400
    assert "5mb" in too_big.json()["detail"].lower()
    mock_upload.assert_not_called()

    # Exact 5MB -> accepted
    exact_5mb = VALID_JPEG + (b"\x00" * (MAX_FILE_SIZE_BYTES - len(VALID_JPEG)))
    assert len(exact_5mb) == MAX_FILE_SIZE_BYTES
    with patch(
        "backend.routes.delivery_documentations.cloudinary.uploader.upload",
        return_value=_fake_cloudinary_upload("resqmate/delivery-proofs/exact5mb"),
    ) as mock_upload:
        ok = client.post(
            "/delivery-documentations/submit",
            data={"request_id": str(req_id), "remarks": VALID_REMARKS},
            files={"proof_file": ("exact.jpg", exact_5mb, "image/jpeg")},
            headers=staff_a["headers"],
        )
    assert ok.status_code == 200
    mock_upload.assert_called_once()


def test_rejected_document_allows_resubmission_while_pending_and_approved_block_duplicates(client):
    admin, staff_a, _, _, req_id = _setup_assigned_processing_request(client)

    # 1. First submission succeeds -> pending_review
    with patch(
        "backend.routes.delivery_documentations.cloudinary.uploader.upload",
        return_value=_fake_cloudinary_upload("resqmate/delivery-proofs/attempt_1"),
    ):
        first = client.post(
            "/delivery-documentations/submit",
            data={"request_id": str(req_id), "remarks": VALID_REMARKS},
            files={"proof_file": ("p1.jpg", VALID_JPEG, "image/jpeg")},
            headers=staff_a["headers"],
        )
    assert first.status_code == 200

    # 2. Duplicate while pending_review is rejected
    with patch("backend.routes.delivery_documentations.cloudinary.uploader.upload") as mock_upload:
        dup_pending = client.post(
            "/delivery-documentations/submit",
            data={"request_id": str(req_id), "remarks": VALID_REMARKS},
            files={"proof_file": ("p2.jpg", VALID_JPEG, "image/jpeg")},
            headers=staff_a["headers"],
        )
    assert dup_pending.status_code == 400
    assert "already submitted" in dup_pending.json()["detail"].lower()
    mock_upload.assert_not_called()

    # 3. Admin rejects first doc -> request returns to processing
    docs = client.get("/delivery-documentations/", headers=admin["headers"]).json()
    doc1_id = docs[0]["documentation_id"]
    rej = client.put(f"/delivery-documentations/{doc1_id}/reject", headers=admin["headers"])
    assert rej.status_code == 200

    with engine.connect() as conn:
        assert conn.execute(text("SELECT status FROM assistance_requests WHERE request_id = :rid"), {"rid": req_id}).scalar() == "processing"
        assert conn.execute(text("SELECT status FROM delivery_documentations WHERE documentation_id = :did"), {"did": doc1_id}).scalar() == "rejected"

    # Repeated reject/approve on already-rejected doc is rejected
    assert client.put(f"/delivery-documentations/{doc1_id}/reject", headers=admin["headers"]).status_code == 400
    assert client.put(f"/delivery-documentations/{doc1_id}/approve", headers=admin["headers"]).status_code == 400

    # 4. Staff resubmits cleanly after rejection (historical rejected row preserved!)
    with patch(
        "backend.routes.delivery_documentations.cloudinary.uploader.upload",
        return_value=_fake_cloudinary_upload("resqmate/delivery-proofs/attempt_2"),
    ):
        resubmit = client.post(
            "/delivery-documentations/submit",
            data={"request_id": str(req_id), "remarks": VALID_REMARKS},
            files={"proof_file": ("p2.png", VALID_PNG, "image/png")},
            headers=staff_a["headers"],
        )
    assert resubmit.status_code == 200

    docs_after = client.get("/delivery-documentations/", headers=admin["headers"]).json()
    assert len(docs_after) == 2
    doc2_id = docs_after[0]["documentation_id"]
    assert doc2_id != doc1_id

    # 5. Admin approves resubmitted doc -> request becomes completed
    app_res = client.put(f"/delivery-documentations/{doc2_id}/approve", headers=admin["headers"])
    assert app_res.status_code == 200
    with engine.connect() as conn:
        assert conn.execute(text("SELECT status FROM assistance_requests WHERE request_id = :rid"), {"rid": req_id}).scalar() == "completed"
        assert conn.execute(text("SELECT status FROM delivery_documentations WHERE documentation_id = :did"), {"did": doc2_id}).scalar() == "approved"

    # Repeated approve/reject on approved doc is rejected
    assert client.put(f"/delivery-documentations/{doc2_id}/approve", headers=admin["headers"]).status_code == 400
    assert client.put(f"/delivery-documentations/{doc2_id}/reject", headers=admin["headers"]).status_code == 400

    # Duplicate submission after approval is rejected (even if request status were somehow toggled)
    with patch("backend.routes.delivery_documentations.cloudinary.uploader.upload") as mock_upload:
        dup_approved = client.post(
            "/delivery-documentations/submit",
            data={"request_id": str(req_id), "remarks": VALID_REMARKS},
            files={"proof_file": ("p3.pdf", VALID_PDF, "application/pdf")},
            headers=staff_a["headers"],
        )
    assert dup_approved.status_code == 400
    mock_upload.assert_not_called()


def test_request_status_eligibility_and_authorization_guards(client):
    admin, staff_a, staff_b, customer, req_id = _setup_assigned_processing_request(client)

    # Unauthorized submissions (unauthenticated, customer, admin, unassigned staff)
    with patch("backend.routes.delivery_documentations.cloudinary.uploader.upload") as mock_upload:
        assert (
            client.post(
                "/delivery-documentations/submit",
                data={"request_id": str(req_id), "remarks": VALID_REMARKS},
                files={"proof_file": ("p.jpg", VALID_JPEG, "image/jpeg")},
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/delivery-documentations/submit",
                data={"request_id": str(req_id), "remarks": VALID_REMARKS},
                files={"proof_file": ("p.jpg", VALID_JPEG, "image/jpeg")},
                headers=customer["headers"],
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/delivery-documentations/submit",
                data={"request_id": str(req_id), "remarks": VALID_REMARKS},
                files={"proof_file": ("p.jpg", VALID_JPEG, "image/jpeg")},
                headers=admin["headers"],
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/delivery-documentations/submit",
                data={"request_id": str(req_id), "remarks": VALID_REMARKS},
                files={"proof_file": ("p.jpg", VALID_JPEG, "image/jpeg")},
                headers=staff_b["headers"],
            ).status_code
            == 403
        )
        # Nonexistent request -> 404
        assert (
            client.post(
                "/delivery-documentations/submit",
                data={"request_id": "99999", "remarks": VALID_REMARKS},
                files={"proof_file": ("p.jpg", VALID_JPEG, "image/jpeg")},
                headers=staff_a["headers"],
            ).status_code
            == 404
        )
        # Ineligible request statuses -> 400
        for ineligible_status in ("pending", "awaiting_confirmation", "completed", "rejected", "cancelled"):
            with engine.begin() as conn:
                conn.execute(
                    text("UPDATE assistance_requests SET status = :st WHERE request_id = :rid"),
                    {"st": ineligible_status, "rid": req_id},
                )
            res = client.post(
                "/delivery-documentations/submit",
                data={"request_id": str(req_id), "remarks": VALID_REMARKS},
                files={"proof_file": ("p.jpg", VALID_JPEG, "image/jpeg")},
                headers=staff_a["headers"],
            )
            assert res.status_code == 400
        mock_upload.assert_not_called()

    # Unauthorized approve/reject/list
    assert client.get("/delivery-documentations/", headers=staff_a["headers"]).status_code == 403
    assert client.get("/delivery-documentations/", headers=customer["headers"]).status_code == 403
    assert client.put("/delivery-documentations/1/approve", headers=staff_a["headers"]).status_code == 403
    assert client.put("/delivery-documentations/1/reject", headers=customer["headers"]).status_code == 403


def test_cloudinary_failure_is_sanitized_and_db_failure_triggers_best_effort_cleanup(client, caplog):
    _, staff_a, _, _, req_id = _setup_assigned_processing_request(client)

    # 1. Cloudinary upload failure returns sanitized 502 without leaking secret/internal details
    with caplog.at_level(logging.ERROR, logger="backend.routes.delivery_documentations"):
        with patch(
            "backend.routes.delivery_documentations.cloudinary.uploader.upload",
            side_effect=RuntimeError("api_key=123456-secret-invalid-signature"),
        ):
            fail_res = client.post(
                "/delivery-documentations/submit",
                data={"request_id": str(req_id), "remarks": VALID_REMARKS},
                files={"proof_file": ("p.jpg", VALID_JPEG, "image/jpeg")},
                headers=staff_a["headers"],
            )
    assert fail_res.status_code == 502
    assert "api_key" not in fail_res.text
    assert "123456" not in fail_res.text
    assert any("Cloudinary upload failed" in rec.message for rec in caplog.records)

    # 2. DB failure after successful Cloudinary upload triggers destroy(public_id) cleanup
    caplog.clear()
    with patch(
        "backend.routes.delivery_documentations.cloudinary.uploader.upload",
        return_value=_fake_cloudinary_upload("resqmate/delivery-proofs/orphan_1", resource_type="image"),
    ) as mock_upload, patch(
        "backend.routes.delivery_documentations.cloudinary.uploader.destroy",
        return_value={"result": "ok"},
    ) as mock_destroy, patch(
        "backend.routes.delivery_documentations.engine.begin",
        side_effect=RuntimeError("simulated-db-write-crash"),
    ):
        db_fail = client.post(
            "/delivery-documentations/submit",
            data={"request_id": str(req_id), "remarks": VALID_REMARKS},
            files={"proof_file": ("p.jpg", VALID_JPEG, "image/jpeg")},
            headers=staff_a["headers"],
        )

    assert db_fail.status_code == 500
    assert "simulated-db-write-crash" not in db_fail.text
    mock_upload.assert_called_once()
    mock_destroy.assert_called_once_with("resqmate/delivery-proofs/orphan_1", resource_type="image")

    # 3. Cleanup failure itself is logged (never silently hidden) while still returning sanitized 500
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="backend.routes.delivery_documentations"):
        with patch(
            "backend.routes.delivery_documentations.cloudinary.uploader.upload",
            return_value=_fake_cloudinary_upload("resqmate/delivery-proofs/orphan_2", resource_type="raw"),
        ), patch(
            "backend.routes.delivery_documentations.cloudinary.uploader.destroy",
            side_effect=RuntimeError("cloudinary-destroy-network-timeout"),
        ) as mock_destroy_fail, patch(
            "backend.routes.delivery_documentations.engine.begin",
            side_effect=RuntimeError("simulated-db-write-crash-2"),
        ):
            cleanup_fail_res = client.post(
                "/delivery-documentations/submit",
                data={"request_id": str(req_id), "remarks": VALID_REMARKS},
                files={"proof_file": ("p.pdf", VALID_PDF, "application/pdf")},
                headers=staff_a["headers"],
            )

    assert cleanup_fail_res.status_code == 500
    mock_destroy_fail.assert_called_once_with("resqmate/delivery-proofs/orphan_2", resource_type="raw")
    assert any("Failed to clean up orphaned Cloudinary asset" in rec.message for rec in caplog.records)


def test_concurrent_duplicate_submissions_persist_one_and_clean_up_losing_cloudinary_upload(client):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    _, staff_a, _, _, req_id = _setup_assigned_processing_request(client)
    barrier = threading.Barrier(2, timeout=5)
    counter = {"n": 0}
    counter_lock = threading.Lock()

    def _synchronized_upload(_file_bytes, **_kwargs):
        with counter_lock:
            counter["n"] += 1
            idx = counter["n"]
        barrier.wait()
        return _fake_cloudinary_upload(f"resqmate/delivery-proofs/race_{idx}", resource_type="image")

    def _submit():
        return client.post(
            "/delivery-documentations/submit",
            data={"request_id": str(req_id), "remarks": VALID_REMARKS},
            files={"proof_file": ("race.jpg", VALID_JPEG, "image/jpeg")},
            headers=staff_a["headers"],
        ).status_code

    with patch(
        "backend.routes.delivery_documentations.cloudinary.uploader.upload",
        side_effect=_synchronized_upload,
    ), patch(
        "backend.routes.delivery_documentations.cloudinary.uploader.destroy",
        return_value={"result": "ok"},
    ) as mock_destroy:
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = sorted(f.result() for f in [pool.submit(_submit), pool.submit(_submit)])

    assert statuses == [200, 400]
    # Losing concurrent submission must clean up its orphaned Cloudinary upload
    assert mock_destroy.call_count == 1
    with engine.connect() as conn:
        doc_count = conn.execute(
            text("SELECT COUNT(*) FROM delivery_documentations WHERE request_id = :rid"),
            {"rid": req_id},
        ).scalar()
        req_status = conn.execute(
            text("SELECT status FROM assistance_requests WHERE request_id = :rid"),
            {"rid": req_id},
        ).scalar()
    assert doc_count == 1
    assert req_status == "awaiting_verification"


def test_second_eligibility_check_failure_cleans_up_cloudinary_upload(client):
    _, staff_a, _, _, req_id = _setup_assigned_processing_request(client)

    def _upload_while_request_becomes_cancelled(_file_bytes, **_kwargs):
        # Simulate another admin cancelling the request during the external Cloudinary upload
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE assistance_requests SET status = 'cancelled' WHERE request_id = :rid"),
                {"rid": req_id},
            )
        return _fake_cloudinary_upload("resqmate/delivery-proofs/stale_req_1", resource_type="image")

    with patch(
        "backend.routes.delivery_documentations.cloudinary.uploader.upload",
        side_effect=_upload_while_request_becomes_cancelled,
    ), patch(
        "backend.routes.delivery_documentations.cloudinary.uploader.destroy",
        return_value={"result": "ok"},
    ) as mock_destroy:
        res = client.post(
            "/delivery-documentations/submit",
            data={"request_id": str(req_id), "remarks": VALID_REMARKS},
            files={"proof_file": ("p.jpg", VALID_JPEG, "image/jpeg")},
            headers=staff_a["headers"],
        )

    assert res.status_code == 400
    mock_destroy.assert_called_once_with("resqmate/delivery-proofs/stale_req_1", resource_type="image")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM delivery_documentations")).scalar() == 0
        assert (
            conn.execute(text("SELECT status FROM assistance_requests WHERE request_id = :rid"), {"rid": req_id}).scalar()
            == "cancelled"
        )


def test_concurrent_approve_reject_and_double_approve_allow_only_one_transition(client):
    from concurrent.futures import ThreadPoolExecutor

    admin, staff_a, _, _, req_id = _setup_assigned_processing_request(client)

    # Case 1: Concurrent approve vs reject
    with patch(
        "backend.routes.delivery_documentations.cloudinary.uploader.upload",
        return_value=_fake_cloudinary_upload("resqmate/delivery-proofs/conc_1"),
    ):
        assert (
            client.post(
                "/delivery-documentations/submit",
                data={"request_id": str(req_id), "remarks": VALID_REMARKS},
                files={"proof_file": ("p.jpg", VALID_JPEG, "image/jpeg")},
                headers=staff_a["headers"],
            ).status_code
            == 200
        )
    doc_id_1 = client.get("/delivery-documentations/", headers=admin["headers"]).json()[0]["documentation_id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_app = pool.submit(client.put, f"/delivery-documentations/{doc_id_1}/approve", headers=admin["headers"])
        f_rej = pool.submit(client.put, f"/delivery-documentations/{doc_id_1}/reject", headers=admin["headers"])
        statuses = sorted([f_app.result().status_code, f_rej.result().status_code])

    assert statuses == [200, 400]
    with engine.connect() as conn:
        doc_st = conn.execute(
            text("SELECT status FROM delivery_documentations WHERE documentation_id = :did"),
            {"did": doc_id_1},
        ).scalar()
        req_st = conn.execute(
            text("SELECT status FROM assistance_requests WHERE request_id = :rid"),
            {"rid": req_id},
        ).scalar()
    assert (doc_st, req_st) in {("approved", "completed"), ("rejected", "processing")}

    # Case 2: Concurrent double approve on a fresh pending_review doc
    with engine.begin() as conn:
        conn.execute(text("UPDATE delivery_documentations SET status = 'rejected' WHERE documentation_id = :did"), {"did": doc_id_1})
        conn.execute(text("UPDATE assistance_requests SET status = 'processing' WHERE request_id = :rid"), {"rid": req_id})

    with patch(
        "backend.routes.delivery_documentations.cloudinary.uploader.upload",
        return_value=_fake_cloudinary_upload("resqmate/delivery-proofs/conc_2"),
    ):
        assert (
            client.post(
                "/delivery-documentations/submit",
                data={"request_id": str(req_id), "remarks": VALID_REMARKS},
                files={"proof_file": ("p2.jpg", VALID_JPEG, "image/jpeg")},
                headers=staff_a["headers"],
            ).status_code
            == 200
        )
    doc_id_2 = client.get("/delivery-documentations/", headers=admin["headers"]).json()[0]["documentation_id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(client.put, f"/delivery-documentations/{doc_id_2}/approve", headers=admin["headers"])
        f2 = pool.submit(client.put, f"/delivery-documentations/{doc_id_2}/approve", headers=admin["headers"])
        double_statuses = sorted([f1.result().status_code, f2.result().status_code])

    assert double_statuses == [200, 400]
    with engine.connect() as conn:
        assert conn.execute(text("SELECT status FROM delivery_documentations WHERE documentation_id = :did"), {"did": doc_id_2}).scalar() == "approved"
        assert conn.execute(text("SELECT status FROM assistance_requests WHERE request_id = :rid"), {"rid": req_id}).scalar() == "completed"


def test_approve_and_reject_blocked_when_parent_request_not_awaiting_verification(client):
    admin, staff_a, _, _, req_id = _setup_assigned_processing_request(client)

    with patch(
        "backend.routes.delivery_documentations.cloudinary.uploader.upload",
        return_value=_fake_cloudinary_upload("resqmate/delivery-proofs/parent_check"),
    ):
        assert (
            client.post(
                "/delivery-documentations/submit",
                data={"request_id": str(req_id), "remarks": VALID_REMARKS},
                files={"proof_file": ("p.jpg", VALID_JPEG, "image/jpeg")},
                headers=staff_a["headers"],
            ).status_code
            == 200
        )
    doc_id = client.get("/delivery-documentations/", headers=admin["headers"]).json()[0]["documentation_id"]

    for wrong_parent_status in ("cancelled", "rejected", "completed", "processing", "pending"):
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE assistance_requests SET status = :st WHERE request_id = :rid"),
                {"st": wrong_parent_status, "rid": req_id},
            )

        assert client.put(f"/delivery-documentations/{doc_id}/approve", headers=admin["headers"]).status_code == 400
        assert client.put(f"/delivery-documentations/{doc_id}/reject", headers=admin["headers"]).status_code == 400

        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT status FROM delivery_documentations WHERE documentation_id = :did"),
                    {"did": doc_id},
                ).scalar()
                == "pending_review"
            )
            assert (
                conn.execute(
                    text("SELECT status FROM assistance_requests WHERE request_id = :rid"),
                    {"rid": req_id},
                ).scalar()
                == wrong_parent_status
            )


def test_remarks_boundaries_nonexistent_doc_404_and_missing_secure_url_cleanup(client, caplog):
    admin, staff_a, _, _, req_id = _setup_assigned_processing_request(client)

    # Nonexistent documentation IDs return 404
    assert client.put("/delivery-documentations/99999/approve", headers=admin["headers"]).status_code == 404
    assert client.put("/delivery-documentations/99999/reject", headers=admin["headers"]).status_code == 404

    # Remarks < 30 chars and whitespace-padded < 30 chars rejected without calling Cloudinary
    with patch("backend.routes.delivery_documentations.cloudinary.uploader.upload") as mock_upload:
        for bad_remarks in ("Too short remarks", "   " + ("x" * 29) + "   ", " " * 40):
            r = client.post(
                "/delivery-documentations/submit",
                data={"request_id": str(req_id), "remarks": bad_remarks},
                files={"proof_file": ("p.jpg", VALID_JPEG, "image/jpeg")},
                headers=staff_a["headers"],
            )
            assert r.status_code == 400
        mock_upload.assert_not_called()

    # Cloudinary response with public_id but missing secure_url triggers cleanup and returns 502
    with caplog.at_level(logging.ERROR, logger="backend.routes.delivery_documentations"):
        with patch(
            "backend.routes.delivery_documentations.cloudinary.uploader.upload",
            return_value={"public_id": "resqmate/delivery-proofs/no_url_1", "resource_type": "image"},
        ), patch(
            "backend.routes.delivery_documentations.cloudinary.uploader.destroy",
            return_value={"result": "ok"},
        ) as mock_destroy:
            missing_url_res = client.post(
                "/delivery-documentations/submit",
                data={"request_id": str(req_id), "remarks": "A" * 30},  # exact 30-char boundary
                files={"proof_file": ("p.jpg", VALID_JPEG, "image/jpeg")},
                headers=staff_a["headers"],
            )
    assert missing_url_res.status_code == 502
    mock_destroy.assert_called_once_with("resqmate/delivery-proofs/no_url_1", resource_type="image")

    # Exactly 30-character remarks succeeds and writes request_status_history + audit_logs
    with patch(
        "backend.routes.delivery_documentations.cloudinary.uploader.upload",
        return_value=_fake_cloudinary_upload("resqmate/delivery-proofs/exact30"),
    ):
        ok_30 = client.post(
            "/delivery-documentations/submit",
            data={"request_id": str(req_id), "remarks": "B" * 30},
            files={"proof_file": ("p.jpg", VALID_JPEG, "image/jpeg")},
            headers=staff_a["headers"],
        )
    assert ok_30.status_code == 200
    doc_id = client.get("/delivery-documentations/", headers=admin["headers"]).json()[0]["documentation_id"]
    assert client.put(f"/delivery-documentations/{doc_id}/approve", headers=admin["headers"]).status_code == 200

    with engine.connect() as conn:
        history_rows = conn.execute(
            text("SELECT status, updated_by, remarks FROM request_status_history WHERE request_id = :rid"),
            {"rid": req_id},
        ).fetchall()
    assert any(r.status == "awaiting_verification" and r.updated_by == staff_a["user_id"] for r in history_rows)

    logs = client.get("/audit_logs/", headers=admin["headers"]).json()
    descs = [entry["action_description"] for entry in logs]
    assert any(f"uploaded delivery proof for Request #{req_id}" in d for d in descs)
    assert any(f"approved delivery documentation #{doc_id}" in d for d in descs)


def test_incremental_upload_reader_stops_at_5mb_plus_one_byte():
    import asyncio
    from fastapi import HTTPException
    from backend.routes.delivery_documentations import _read_and_validate_upload

    class _CountingUploadFile:
        content_type = "image/jpeg"

        def __init__(self, total_size: int):
            self.remaining = total_size
            self.bytes_read = 0
            self._first = True

        async def read(self, size: int = -1) -> bytes:
            if self.remaining <= 0:
                return b""
            to_read = self.remaining if size < 0 else min(size, self.remaining)
            self.remaining -= to_read
            self.bytes_read += to_read
            if self._first:
                self._first = False
                return VALID_JPEG + (b"\x00" * max(0, to_read - len(VALID_JPEG)))
            return b"\x00" * to_read

    fake_10mb = _CountingUploadFile(10 * 1024 * 1024)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(_read_and_validate_upload(fake_10mb))

    assert exc_info.value.status_code == 400
    assert fake_10mb.bytes_read == MAX_FILE_SIZE_BYTES + 1

