"""
Isolated security & data-integrity regression tests for P1-03B-04
(Request Priority Validation: customer low/medium/high only, admin low/medium/high/critical).

Uses an isolated temporary SQLite database and never connects to production databases.
"""

import os
import shutil
import tempfile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

# Configure isolated test environment BEFORE importing backend modules
_TEST_TMP_DIR = tempfile.mkdtemp(prefix="resqmate_p1_03b_prio_test_")
_TEST_DB_PATH = os.path.join(_TEST_TMP_DIR, "test_resqmate_p1_03b_prio.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_PATH}"
os.environ["JWT_SECRET"] = "p1-03b-priority-isolated-test-jwt-secret-at-least-32-bytes"

from backend.database import Base, engine  # noqa: E402
from backend.main import app  # noqa: E402
from backend.routes.users import pwd_context  # noqa: E402

assert str(engine.url).startswith("sqlite:///") and _TEST_TMP_DIR in str(engine.url), (
    f"Refusing to run tests against non-isolated database: {engine.url}"
)


@pytest.fixture(scope="session", autouse=True)
def cleanup_temp_dir():
    yield
    engine.dispose()
    shutil.rmtree(_TEST_TMP_DIR, ignore_errors=True)


@pytest.fixture(autouse=True)
def reset_database():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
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


def _request_payload(priority: str = "High") -> dict:
    return {
        "assistance_type": "Food",
        "barangay": "Brgy. Uno",
        "city": "Quezon City",
        "province": "Metro Manila",
        "region": "NCR",
        "request_details": "Urgent food supply assistance needed for displaced household members.",
        "priority": priority,
        "calamity_type": "Typhoon",
        "specific_address": "123 Sample St.",
        "requested_items_summary": "Food: 2 packs",
    }


@pytest.mark.parametrize(
    "raw_priority,expected",
    [
        ("Low", "low"),
        ("low", "low"),
        ("  LOW  ", "low"),
        ("Medium", "medium"),
        (" MEDIUM ", "medium"),
        ("High", "high"),
        ("HIGH", "high"),
        ("\thigh\n", "high"),
    ],
)
def test_customer_create_accepts_and_normalizes_low_medium_high(client, raw_priority, expected):
    customer = _seed_and_login(
        client,
        first_name="Custo",
        last_name="Mer",
        email="customer@example.com",
        password="CustomerPassword123!",
        role="community_user",
        phone_number="09170000201",
    )

    res = client.post("/requests/create", json=_request_payload(priority=raw_priority), headers=customer["headers"])
    assert res.status_code == 200
    body = res.json()
    assert body["priority"] == expected
    req_id = body["request_id"]

    with engine.connect() as conn:
        stored = conn.execute(
            text("SELECT priority_level FROM assistance_requests WHERE request_id = :rid"),
            {"rid": req_id},
        ).scalar()
    assert stored == expected


@pytest.mark.parametrize(
    "bad_priority",
    [
        "critical",
        "Critical",
        "  CRITICAL  ",
        "",
        "     ",
        "urgent",
        "super_high",
        "123",
    ],
)
def test_customer_create_rejects_critical_empty_and_invalid_priorities(client, bad_priority):
    customer = _seed_and_login(
        client,
        first_name="Custo",
        last_name="Mer",
        email="customer@example.com",
        password="CustomerPassword123!",
        role="community_user",
        phone_number="09170000201",
    )

    res = client.post("/requests/create", json=_request_payload(priority=bad_priority), headers=customer["headers"])
    assert res.status_code == 400
    assert "invalid priority level" in res.json()["detail"].lower()

    with engine.connect() as conn:
        count = conn.execute(text("SELECT COUNT(*) FROM assistance_requests")).scalar()
    assert count == 0


def test_admin_status_update_accepts_all_four_priorities_and_normalizes_case(client):
    admin = _seed_and_login(
        client,
        first_name="Admin",
        last_name="One",
        email="admin@example.com",
        password="AdminPassword123!",
        role="admin",
        phone_number="09170000200",
    )
    customer = _seed_and_login(
        client,
        first_name="Custo",
        last_name="Mer",
        email="customer@example.com",
        password="CustomerPassword123!",
        role="community_user",
        phone_number="09170000201",
    )

    req_id = client.post("/requests/create", json=_request_payload("Low"), headers=customer["headers"]).json()["request_id"]

    for raw_priority, expected in [
        ("low", "low"),
        (" Medium ", "medium"),
        ("HIGH", "high"),
        ("Critical", "critical"),
        ("  CRITICAL  ", "critical"),
    ]:
        res = client.put(
            f"/requests/{req_id}/status",
            params={"status": "awaiting_confirmation", "priority_level": raw_priority},
            headers=admin["headers"],
        )
        assert res.status_code == 200
        with engine.connect() as conn:
            stored = conn.execute(
                text("SELECT priority_level FROM assistance_requests WHERE request_id = :rid"),
                {"rid": req_id},
            ).scalar()
        assert stored == expected


def test_admin_status_update_rejects_invalid_priorities_and_preserves_status_and_rbac_guards(client):
    admin = _seed_and_login(
        client,
        first_name="Admin",
        last_name="One",
        email="admin@example.com",
        password="AdminPassword123!",
        role="admin",
        phone_number="09170000200",
    )
    customer = _seed_and_login(
        client,
        first_name="Custo",
        last_name="Mer",
        email="customer@example.com",
        password="CustomerPassword123!",
        role="community_user",
        phone_number="09170000201",
    )
    staff = _seed_and_login(
        client,
        first_name="Staff",
        last_name="One",
        email="staff@example.com",
        password="StaffPassword123!",
        role="staff",
        phone_number="09170000202",
    )

    req_id = client.post("/requests/create", json=_request_payload("Medium"), headers=customer["headers"]).json()["request_id"]

    # Unauthorized callers cannot update status or priority
    assert client.put(f"/requests/{req_id}/status", params={"status": "processing", "priority_level": "critical"}).status_code == 401
    assert client.put(
        f"/requests/{req_id}/status",
        params={"status": "processing", "priority_level": "critical"},
        headers=customer["headers"],
    ).status_code == 403
    assert client.put(
        f"/requests/{req_id}/status",
        params={"status": "processing", "priority_level": "critical"},
        headers=staff["headers"],
    ).status_code == 403

    # Invalid priority values rejected BEFORE DB writes
    for bad_priority in ("", "   ", "urgent", "extreme", "p0"):
        res = client.put(
            f"/requests/{req_id}/status",
            params={"status": "processing", "priority_level": bad_priority},
            headers=admin["headers"],
        )
        assert res.status_code == 400
        assert "invalid priority level" in res.json()["detail"].lower()

    # Invalid status validation remains intact
    bad_status = client.put(
        f"/requests/{req_id}/status",
        params={"status": "bogus_status", "priority_level": "critical"},
        headers=admin["headers"],
    )
    assert bad_status.status_code == 400

    # Confirm DB record remained completely unmodified
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT status, priority_level FROM assistance_requests WHERE request_id = :rid"),
            {"rid": req_id},
        ).fetchone()
    assert row.status == "pending"
    assert row.priority_level == "medium"

    # Omitting priority_level keeps existing priority untouched while updating status
    ok_res = client.put(
        f"/requests/{req_id}/status",
        params={"status": "processing"},
        headers=admin["headers"],
    )
    assert ok_res.status_code == 200
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT status, priority_level FROM assistance_requests WHERE request_id = :rid"),
            {"rid": req_id},
        ).fetchone()
    assert row.status == "processing"
    assert row.priority_level == "medium"


def test_completed_request_remains_read_only_and_nonexistent_validates_priority_before_lookup(client):
    admin = _seed_and_login(
        client,
        first_name="Admin",
        last_name="One",
        email="admin@example.com",
        password="AdminPassword123!",
        role="admin",
        phone_number="09170000200",
    )
    customer = _seed_and_login(
        client,
        first_name="Custo",
        last_name="Mer",
        email="customer@example.com",
        password="CustomerPassword123!",
        role="community_user",
        phone_number="09170000201",
    )

    req_id = client.post("/requests/create", json=_request_payload("Low"), headers=customer["headers"]).json()["request_id"]
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE assistance_requests SET status = 'completed' WHERE request_id = :rid"),
            {"rid": req_id},
        )

    # Completed request remains read-only (403) even with valid 'critical' priority
    comp_res = client.put(
        f"/requests/{req_id}/status",
        params={"status": "processing", "priority_level": "critical"},
        headers=admin["headers"],
    )
    assert comp_res.status_code == 403
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT status, priority_level FROM assistance_requests WHERE request_id = :rid"),
            {"rid": req_id},
        ).fetchone()
    assert row.status == "completed"
    assert row.priority_level == "low"

    # Nonexistent request with invalid priority returns 400 BEFORE DB lookup
    bad_nonexistent = client.put(
        "/requests/99999/status",
        params={"status": "processing", "priority_level": "urgent"},
        headers=admin["headers"],
    )
    assert bad_nonexistent.status_code == 400

    # Nonexistent request with valid priority returns 404
    valid_nonexistent = client.put(
        "/requests/99999/status",
        params={"status": "processing", "priority_level": "critical"},
        headers=admin["headers"],
    )
    assert valid_nonexistent.status_code == 404

