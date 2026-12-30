"""
Isolated security regression tests for P1-01 (API RBAC, IDOR, Notification Isolation,
Server-Side Staff Scoping, and Frontend Stored XSS Remediation).

Uses an isolated temporary SQLite database and never connects to production databases.
"""

import os
import re
import shutil
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

# Configure isolated test environment BEFORE importing backend modules
_TEST_TMP_DIR = tempfile.mkdtemp(prefix="resqmate_p1_01_test_")
_TEST_DB_PATH = os.path.join(_TEST_TMP_DIR, "test_resqmate.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_PATH}"
os.environ["JWT_SECRET"] = "test-only-jwt-secret-key-for-p1-01-suite-32bytes"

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
    """Recreate a clean isolated schema before every test."""
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield


@pytest.fixture
def client():
    return TestClient(app)


def _create_user_and_login(
    client: TestClient,
    *,
    first_name: str,
    last_name: str,
    email: str,
    password: str,
    role: str,
    phone_number: str = "",
) -> dict:
    """Seed a user directly in the isolated test DB with the specified role and log in via real /users/login."""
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
    assert login_res.status_code == 200, f"Login failed for {email}: {login_res.text}"
    body = login_res.json()
    return {
        "user_id": user_id,
        "role": body["role"],
        "token": body["token"],
        "headers": {"Authorization": f"Bearer {body['token']}"},
    }


def _request_payload(**overrides) -> dict:
    payload = {
        "assistance_type": "Food",
        "barangay": "Barangay 1",
        "city": "Quezon City",
        "province": "Metro Manila",
        "region": "NCR",
        "request_details": "Urgent food packs needed for five affected families in our street.",
        "priority": "High",
        "calamity_type": "Flood",
        "specific_address": "123 Sample Relief Street, District 1, Quezon City",
        "requested_items_summary": "Food: 5 Packs",
    }
    payload.update(overrides)
    return payload


def _seed_resource(name: str = "Relief Food Pack", qty: int = 100) -> int:
    with engine.begin() as conn:
        res = conn.execute(
            text(
                """
                INSERT INTO resources (resource_name, category, quantity_available, max_stock, unit, location, status)
                VALUES (:name, 'Food', :qty, 100, 'pack', 'QC Warehouse', 'Available')
                """
            ),
            {"name": name, "qty": qty},
        )
        return res.lastrowid


# =====================================================================
# 1. Public Registration Role Lockdown (SEC-01)
# =====================================================================


def test_public_register_cannot_create_admin_account(client):
    res = client.post(
        "/users/register",
        json={
            "first_name": "Evil",
            "last_name": "Attacker",
            "email": "attacker_admin@example.com",
            "password": "Password123!",
            "phone_number": "09171234567",
            "role": "admin",
        },
    )
    assert res.status_code == 200
    assert res.json()["role"] == "community_user"

    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT role FROM users WHERE email = :email"),
            {"email": "attacker_admin@example.com"},
        ).fetchone()
    assert row is not None
    assert row.role == "community_user"


def test_public_register_cannot_create_staff_account(client):
    res = client.post(
        "/users/register",
        json={
            "first_name": "Sneaky",
            "last_name": "Staff",
            "email": "attacker_staff@example.com",
            "password": "Password123!",
            "phone_number": "09171234568",
            "role": "staff",
        },
    )
    assert res.status_code == 200
    assert res.json()["role"] == "community_user"

    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT role FROM users WHERE email = :email"),
            {"email": "attacker_staff@example.com"},
        ).fetchone()
    assert row is not None
    assert row.role == "community_user"


def test_public_register_preserves_legitimate_registration_without_role(client):
    res = client.post(
        "/users/register",
        json={
            "first_name": "Juan",
            "last_name": "Dela Cruz",
            "email": "juan@example.com",
            "password": "Password123!",
            "phone_number": "09171234569",
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["role"] == "community_user"
    assert body["email"] == "juan@example.com"


# =====================================================================
# 2. Notification Isolation & Authorization (SEC-02)
# =====================================================================


def test_notifications_isolated_to_authenticated_user(client):
    admin = _create_user_and_login(
        client, first_name="Admin", last_name="One", email="admin@example.com", password="Password123!", role="admin"
    )
    user_a = _create_user_and_login(
        client, first_name="Alice", last_name="User", email="alice@example.com", password="Password123!", role="community_user"
    )
    user_b = _create_user_and_login(
        client, first_name="Bob", last_name="User", email="bob@example.com", password="Password123!", role="community_user"
    )

    # Legitimate admin notification creation for two different users
    r1 = client.post(
        "/notifications/create",
        params={"user_id": user_a["user_id"], "title": "For Alice", "message": "Alice private update"},
        headers=admin["headers"],
    )
    r2 = client.post(
        "/notifications/create",
        params={"user_id": user_b["user_id"], "title": "For Bob", "message": "Bob private update"},
        headers=admin["headers"],
    )
    assert r1.status_code == 200
    assert r2.status_code == 200

    res_a = client.get("/notifications/", headers=user_a["headers"])
    assert res_a.status_code == 200
    notifs_a = res_a.json()
    assert len(notifs_a) == 1
    assert notifs_a[0]["user_id"] == user_a["user_id"]
    assert notifs_a[0]["title"] == "For Alice"

    res_b = client.get("/notifications/", headers=user_b["headers"])
    assert res_b.status_code == 200
    notifs_b = res_b.json()
    assert len(notifs_b) == 1
    assert notifs_b[0]["user_id"] == user_b["user_id"]
    assert notifs_b[0]["title"] == "For Bob"


def test_non_admin_and_unauthenticated_cannot_create_or_read_notifications(client):
    user_a = _create_user_and_login(
        client, first_name="Alice", last_name="User", email="alice@example.com", password="Password123!", role="community_user"
    )
    staff = _create_user_and_login(
        client, first_name="Staff", last_name="One", email="staff@example.com", password="Password123!", role="staff"
    )

    assert client.get("/notifications/").status_code == 401
    assert (
        client.post(
            "/notifications/create",
            params={"user_id": user_a["user_id"], "title": "Spoof", "message": "Unauth"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/notifications/create",
            params={"user_id": user_a["user_id"], "title": "Spoof", "message": "Customer"},
            headers=user_a["headers"],
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/notifications/create",
            params={"user_id": user_a["user_id"], "title": "Spoof", "message": "Staff"},
            headers=staff["headers"],
        ).status_code
        == 403
    )


# =====================================================================
# 3. Request Ownership, Identity Enforcement & Status Allowlist
# =====================================================================


def test_request_creation_always_uses_authenticated_user_identity(client):
    user_a = _create_user_and_login(
        client, first_name="Alice", last_name="User", email="alice@example.com", password="Password123!", role="community_user"
    )
    user_b = _create_user_and_login(
        client, first_name="Bob", last_name="User", email="bob@example.com", password="Password123!", role="community_user"
    )

    # User A attempts to impersonate User B by supplying user_b's ID in payload
    res = client.post(
        "/requests/create",
        json=_request_payload(user_id=user_b["user_id"]),
        headers=user_a["headers"],
    )
    assert res.status_code == 200
    body = res.json()
    assert body["user_id"] == user_a["user_id"]

    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT user_id FROM assistance_requests WHERE request_id = :rid"),
            {"rid": body["request_id"]},
        ).fetchone()
    assert row is not None
    assert row.user_id == user_a["user_id"]

    # Also works cleanly when user_id is omitted
    res2 = client.post("/requests/create", json=_request_payload(), headers=user_a["headers"])
    assert res2.status_code == 200
    assert res2.json()["user_id"] == user_a["user_id"]


def test_request_detail_ownership_staff_assignment_and_404(client):
    admin = _create_user_and_login(
        client, first_name="Admin", last_name="One", email="admin@example.com", password="Password123!", role="admin"
    )
    user_a = _create_user_and_login(
        client, first_name="Alice", last_name="User", email="alice@example.com", password="Password123!", role="community_user"
    )
    user_b = _create_user_and_login(
        client, first_name="Bob", last_name="User", email="bob@example.com", password="Password123!", role="community_user"
    )
    staff_a = _create_user_and_login(
        client, first_name="Staff", last_name="A", email="staffa@example.com", password="Password123!", role="staff"
    )
    staff_b = _create_user_and_login(
        client, first_name="Staff", last_name="B", email="staffb@example.com", password="Password123!", role="staff"
    )

    req_id = client.post("/requests/create", json=_request_payload(), headers=user_a["headers"]).json()["request_id"]
    resource_id = _seed_resource()

    # Assign req_id to staff_a via distribution
    dist_res = client.post(
        "/distributions/create",
        params={"request_id": req_id, "resource_id": resource_id, "staff_id": staff_a["user_id"], "quantity_given": 5},
        headers=admin["headers"],
    )
    assert dist_res.status_code == 200

    # Allowed: owner, assigned staff, admin
    assert client.get(f"/requests/{req_id}", headers=user_a["headers"]).status_code == 200
    assert client.get(f"/requests/{req_id}", headers=staff_a["headers"]).status_code == 200
    assert client.get(f"/requests/{req_id}", headers=admin["headers"]).status_code == 200

    # Denied: other community user, unassigned staff, unauthenticated
    assert client.get(f"/requests/{req_id}", headers=user_b["headers"]).status_code == 403
    assert client.get(f"/requests/{req_id}", headers=staff_b["headers"]).status_code == 403
    assert client.get(f"/requests/{req_id}").status_code == 401

    # Nonexistent request returns 404 across roles
    assert client.get("/requests/99999", headers=user_a["headers"]).status_code == 404
    assert client.get("/requests/99999", headers=staff_b["headers"]).status_code == 404
    assert client.get("/requests/99999", headers=admin["headers"]).status_code == 404

    # /requests/user/{user_id} blocks other community users and staff
    assert client.get(f"/requests/user/{user_a['user_id']}", headers=user_a["headers"]).status_code == 200
    assert client.get(f"/requests/user/{user_a['user_id']}", headers=admin["headers"]).status_code == 200
    assert client.get(f"/requests/user/{user_a['user_id']}", headers=user_b["headers"]).status_code == 403
    assert client.get(f"/requests/user/{user_a['user_id']}", headers=staff_b["headers"]).status_code == 403


def test_update_request_status_validates_allowlist_and_uses_admin_jwt_identity(client):
    admin = _create_user_and_login(
        client, first_name="Admin", last_name="One", email="admin@example.com", password="Password123!", role="admin"
    )
    user_a = _create_user_and_login(
        client, first_name="Alice", last_name="User", email="alice@example.com", password="Password123!", role="community_user"
    )
    staff_a = _create_user_and_login(
        client, first_name="Staff", last_name="A", email="staffa@example.com", password="Password123!", role="staff"
    )

    req_id = client.post("/requests/create", json=_request_payload(), headers=user_a["headers"]).json()["request_id"]

    # Non-admin denied
    assert (
        client.put(f"/requests/{req_id}/status", params={"status": "processing"}, headers=user_a["headers"]).status_code
        == 403
    )
    assert (
        client.put(f"/requests/{req_id}/status", params={"status": "processing"}, headers=staff_a["headers"]).status_code
        == 403
    )

    # Invalid status rejected with 400
    bad_status = client.put(
        f"/requests/{req_id}/status",
        params={"status": "hacked_status", "updated_by": user_a["user_id"]},
        headers=admin["headers"],
    )
    assert bad_status.status_code == 400

    # Valid status succeeds and records authenticated admin_id (ignoring spoofed updated_by)
    ok_res = client.put(
        f"/requests/{req_id}/status",
        params={"status": "processing", "updated_by": user_a["user_id"]},
        headers=admin["headers"],
    )
    assert ok_res.status_code == 200

    with engine.connect() as conn:
        hist = conn.execute(
            text("SELECT updated_by, status FROM request_status_history WHERE request_id = :rid"),
            {"rid": req_id},
        ).fetchone()
    assert hist is not None
    assert hist.updated_by == admin["user_id"]
    assert hist.status == "processing"


# =====================================================================
# 4. Request History Authorization (SEC-05)
# =====================================================================


def test_request_history_authorization_and_admin_creation(client):
    admin = _create_user_and_login(
        client, first_name="Admin", last_name="One", email="admin@example.com", password="Password123!", role="admin"
    )
    user_a = _create_user_and_login(
        client, first_name="Alice", last_name="User", email="alice@example.com", password="Password123!", role="community_user"
    )
    user_b = _create_user_and_login(
        client, first_name="Bob", last_name="User", email="bob@example.com", password="Password123!", role="community_user"
    )
    staff_a = _create_user_and_login(
        client, first_name="Staff", last_name="A", email="staffa@example.com", password="Password123!", role="staff"
    )
    staff_b = _create_user_and_login(
        client, first_name="Staff", last_name="B", email="staffb@example.com", password="Password123!", role="staff"
    )

    req_id = client.post("/requests/create", json=_request_payload(), headers=user_a["headers"]).json()["request_id"]
    resource_id = _seed_resource()
    client.post(
        "/distributions/create",
        params={"request_id": req_id, "resource_id": resource_id, "staff_id": staff_a["user_id"], "quantity_given": 2},
        headers=admin["headers"],
    )

    # Non-admin cannot create history records
    assert (
        client.post(
            "/history/create",
            params={"request_id": req_id, "updated_by": admin["user_id"], "status": "processing", "remarks": "Forged"},
            headers=user_a["headers"],
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/history/create",
            params={"request_id": req_id, "updated_by": admin["user_id"], "status": "processing", "remarks": "Forged"},
            headers=staff_a["headers"],
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/history/create",
            params={"request_id": req_id, "status": "processing", "remarks": "Unauth"},
        ).status_code
        == 401
    )

    # Admin creating history validates status and uses JWT admin_id (ignoring spoofed updated_by)
    assert (
        client.post(
            "/history/create",
            params={"request_id": req_id, "updated_by": user_b["user_id"], "status": "bogus", "remarks": "Bad"},
            headers=admin["headers"],
        ).status_code
        == 400
    )
    create_res = client.post(
        "/history/create",
        params={"request_id": req_id, "updated_by": user_b["user_id"], "status": "processing", "remarks": "Verified"},
        headers=admin["headers"],
    )
    assert create_res.status_code == 200

    # Allowed readers: owner, assigned staff, admin
    for actor in (user_a, staff_a, admin):
        res = client.get(f"/history/{req_id}", headers=actor["headers"])
        assert res.status_code == 200
        rows = res.json()
        assert len(rows) == 1
        assert rows[0]["updated_by"] == admin["user_id"]
        assert rows[0]["remarks"] == "Verified"

    # Denied readers: other community user, unassigned staff, unauthenticated
    assert client.get(f"/history/{req_id}", headers=user_b["headers"]).status_code == 403
    assert client.get(f"/history/{req_id}", headers=staff_b["headers"]).status_code == 403
    assert client.get(f"/history/{req_id}").status_code == 401

    # Nonexistent request returns 404
    assert client.get("/history/99999", headers=admin["headers"]).status_code == 404
    assert client.get("/history/99999", headers=user_a["headers"]).status_code == 404
    assert client.get("/history/99999", headers=staff_b["headers"]).status_code == 404


# =====================================================================
# 5. Dashboard & Resource Authorization (SEC-07, SEC-09)
# =====================================================================


def test_dashboard_requires_admin(client):
    admin = _create_user_and_login(
        client, first_name="Admin", last_name="One", email="admin@example.com", password="Password123!", role="admin"
    )
    user_a = _create_user_and_login(
        client, first_name="Alice", last_name="User", email="alice@example.com", password="Password123!", role="community_user"
    )
    staff = _create_user_and_login(
        client, first_name="Staff", last_name="One", email="staff@example.com", password="Password123!", role="staff"
    )

    assert client.get("/dashboard/").status_code == 401
    assert client.get("/dashboard/", headers=user_a["headers"]).status_code == 403
    assert client.get("/dashboard/", headers=staff["headers"]).status_code == 403

    admin_res = client.get("/dashboard/", headers=admin["headers"])
    assert admin_res.status_code == 200
    assert "total_requests" in admin_res.json()


def test_resources_restricted_to_admin_and_staff(client):
    admin = _create_user_and_login(
        client, first_name="Admin", last_name="One", email="admin@example.com", password="Password123!", role="admin"
    )
    user_a = _create_user_and_login(
        client, first_name="Alice", last_name="User", email="alice@example.com", password="Password123!", role="community_user"
    )
    staff = _create_user_and_login(
        client, first_name="Staff", last_name="One", email="staff@example.com", password="Password123!", role="staff"
    )
    _seed_resource("Clean Water", qty=50)

    assert client.get("/resources/").status_code == 401
    assert client.get("/resources/", headers=user_a["headers"]).status_code == 403

    admin_res = client.get("/resources/", headers=admin["headers"])
    staff_res = client.get("/resources/", headers=staff["headers"])
    assert admin_res.status_code == 200
    assert staff_res.status_code == 200
    assert len(admin_res.json()) == 1
    assert len(staff_res.json()) == 1


# =====================================================================
# 6. Server-Side Staff Data Scoping & Join Deduplication (SEC-09)
# =====================================================================


def test_staff_requests_and_distributions_scoped_in_sql_without_duplicates(client):
    admin = _create_user_and_login(
        client, first_name="Admin", last_name="One", email="admin@example.com", password="Password123!", role="admin"
    )
    user_a = _create_user_and_login(
        client, first_name="Alice", last_name="User", email="alice@example.com", password="Password123!", role="community_user"
    )
    staff_a = _create_user_and_login(
        client, first_name="Staff", last_name="A", email="staffa@example.com", password="Password123!", role="staff"
    )
    staff_b = _create_user_and_login(
        client, first_name="Staff", last_name="B", email="staffb@example.com", password="Password123!", role="staff"
    )

    req_1 = client.post("/requests/create", json=_request_payload(), headers=user_a["headers"]).json()["request_id"]
    req_2 = client.post("/requests/create", json=_request_payload(), headers=user_a["headers"]).json()["request_id"]
    req_unassigned = client.post("/requests/create", json=_request_payload(), headers=user_a["headers"]).json()["request_id"]

    res_food = _seed_resource("Food Pack", qty=100)
    res_water = _seed_resource("Water Jug", qty=100)

    # Assign TWO distributions for req_1 to staff_a (checks deduplication)
    assert (
        client.post(
            "/distributions/create",
            params={"request_id": req_1, "resource_id": res_food, "staff_id": staff_a["user_id"], "quantity_given": 5},
            headers=admin["headers"],
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/distributions/create",
            params={"request_id": req_1, "resource_id": res_water, "staff_id": staff_a["user_id"], "quantity_given": 3},
            headers=admin["headers"],
        ).status_code
        == 200
    )
    # Assign ONE distribution for req_2 to staff_b
    assert (
        client.post(
            "/distributions/create",
            params={"request_id": req_2, "resource_id": res_food, "staff_id": staff_b["user_id"], "quantity_given": 4},
            headers=admin["headers"],
        ).status_code
        == 200
    )

    # GET /requests/ scoped per staff without duplicate rows
    staff_a_reqs = client.get("/requests/", headers=staff_a["headers"]).json()
    staff_b_reqs = client.get("/requests/", headers=staff_b["headers"]).json()
    admin_reqs = client.get("/requests/", headers=admin["headers"]).json()

    assert [r["request_id"] for r in staff_a_reqs] == [req_1]
    assert [r["request_id"] for r in staff_b_reqs] == [req_2]
    assert set(r["request_id"] for r in admin_reqs) == {req_1, req_2, req_unassigned}
    assert len(admin_reqs) == 3  # No duplicate rows even with 2 distributions on req_1

    # Community user cannot list all requests
    assert client.get("/requests/", headers=user_a["headers"]).status_code == 403

    # GET /distributions/ scoped per staff
    staff_a_dists = client.get("/distributions/", headers=staff_a["headers"]).json()
    staff_b_dists = client.get("/distributions/", headers=staff_b["headers"]).json()
    admin_dists = client.get("/distributions/", headers=admin["headers"]).json()

    assert len(staff_a_dists) == 2
    assert all(d["staff_id"] == staff_a["user_id"] for d in staff_a_dists)
    assert len(staff_b_dists) == 1
    assert all(d["staff_id"] == staff_b["user_id"] for d in staff_b_dists)
    assert len(admin_dists) == 3
    assert client.get("/distributions/", headers=user_a["headers"]).status_code == 403


def test_multi_staff_shared_request_visibility_dedup_and_latest_assignment(client):
    admin = _create_user_and_login(
        client, first_name="Admin", last_name="One", email="admin@example.com", password="Password123!", role="admin"
    )
    user_a = _create_user_and_login(
        client, first_name="Alice", last_name="User", email="alice@example.com", password="Password123!", role="community_user"
    )
    # Create staff_a BEFORE staff_b so staff_a["user_id"] < staff_b["user_id"]
    staff_a = _create_user_and_login(
        client, first_name="Staff", last_name="Alpha", email="staffa@example.com", password="Password123!", role="staff"
    )
    staff_b = _create_user_and_login(
        client, first_name="Staff", last_name="Beta", email="staffb@example.com", password="Password123!", role="staff"
    )
    staff_c = _create_user_and_login(
        client, first_name="Staff", last_name="Gamma", email="staffc@example.com", password="Password123!", role="staff"
    )
    assert staff_a["user_id"] < staff_b["user_id"]

    req_id = client.post("/requests/create", json=_request_payload(), headers=user_a["headers"]).json()["request_id"]
    res_food = _seed_resource("Food Pack", qty=100)
    res_water = _seed_resource("Water Jug", qty=100)

    # First assign staff_b (higher user_id), then assign staff_a (lower user_id) to the SAME request
    assert (
        client.post(
            "/distributions/create",
            params={"request_id": req_id, "resource_id": res_food, "staff_id": staff_b["user_id"], "quantity_given": 2},
            headers=admin["headers"],
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/distributions/create",
            params={"request_id": req_id, "resource_id": res_water, "staff_id": staff_a["user_id"], "quantity_given": 3},
            headers=admin["headers"],
        ).status_code
        == 200
    )

    # Create one history entry so we verify no duplicate history rows from multiple distributions
    assert (
        client.post(
            "/history/create",
            params={"request_id": req_id, "status": "processing", "remarks": "Assigned two teams"},
            headers=admin["headers"],
        ).status_code
        == 200
    )

    # Both assigned staff see the request once, with detail and non-duplicated history access
    for assigned_staff, expected_name in ((staff_a, "Staff Alpha"), (staff_b, "Staff Beta")):
        reqs = client.get("/requests/", headers=assigned_staff["headers"]).json()
        assert [r["request_id"] for r in reqs] == [req_id]
        assert reqs[0]["assigned_staff"] == expected_name
        assert client.get(f"/requests/{req_id}", headers=assigned_staff["headers"]).status_code == 200
        hist_res = client.get(f"/history/{req_id}", headers=assigned_staff["headers"])
        assert hist_res.status_code == 200
        assert len(hist_res.json()) == 1

    # Unassigned staff_c is blocked across list, detail, and history
    assert client.get("/requests/", headers=staff_c["headers"]).json() == []
    assert client.get("/distributions/", headers=staff_c["headers"]).json() == []
    assert client.get(f"/requests/{req_id}", headers=staff_c["headers"]).status_code == 403
    assert client.get(f"/history/{req_id}", headers=staff_c["headers"]).status_code == 403

    # Admin sees req_id once and assigned_staff reflects the LATEST distribution (Staff Alpha, not MAX(staff_id))
    admin_reqs = client.get("/requests/", headers=admin["headers"]).json()
    assert len(admin_reqs) == 1
    assert admin_reqs[0]["request_id"] == req_id
    assert admin_reqs[0]["assigned_staff"] == "Staff Alpha"


def test_request_creation_role_enforcement_empty_history_and_status_edge_cases(client):
    admin = _create_user_and_login(
        client, first_name="Admin", last_name="One", email="admin@example.com", password="Password123!", role="admin"
    )
    user_a = _create_user_and_login(
        client, first_name="Alice", last_name="User", email="alice@example.com", password="Password123!", role="community_user"
    )
    user_b = _create_user_and_login(
        client, first_name="Bob", last_name="User", email="bob@example.com", password="Password123!", role="community_user"
    )
    staff_a = _create_user_and_login(
        client, first_name="Staff", last_name="A", email="staffa@example.com", password="Password123!", role="staff"
    )

    # Non-customer roles and unauthenticated callers cannot create requests
    assert client.post("/requests/create", json=_request_payload()).status_code == 401
    assert client.post("/requests/create", json=_request_payload(), headers=admin["headers"]).status_code == 403
    assert client.post("/requests/create", json=_request_payload(), headers=staff_a["headers"]).status_code == 403

    req_id = client.post("/requests/create", json=_request_payload(), headers=user_a["headers"]).json()["request_id"]

    # Empty history returns 200 [] for owner and admin, while still returning 403 for unauthorized users
    assert client.get(f"/history/{req_id}", headers=user_a["headers"]).json() == []
    assert client.get(f"/history/{req_id}", headers=admin["headers"]).json() == []
    assert client.get(f"/history/{req_id}", headers=user_b["headers"]).status_code == 403
    assert client.get(f"/history/{req_id}", headers=staff_a["headers"]).status_code == 403

    # Whitespace-only status is rejected with 400; padded mixed-case valid status normalizes without updated_by param
    assert (
        client.put(f"/requests/{req_id}/status", params={"status": "   "}, headers=admin["headers"]).status_code
        == 400
    )
    ok_res = client.put(
        f"/requests/{req_id}/status",
        params={"status": "  PROCESSING  "},
        headers=admin["headers"],
    )
    assert ok_res.status_code == 200

    hist_rows = client.get(f"/history/{req_id}", headers=admin["headers"]).json()
    assert len(hist_rows) == 1
    assert hist_rows[0]["status"] == "processing"
    assert hist_rows[0]["updated_by"] == admin["user_id"]

    # Trailing-slash-free URLs used by frontend (admin-dashboard.js, admin-resources.js) preserve auth enforcement
    assert client.get("/dashboard").status_code == 401
    assert client.get("/dashboard", headers=user_a["headers"]).status_code == 403
    assert client.get("/dashboard", headers=admin["headers"]).status_code == 200
    assert client.get("/resources", headers=user_a["headers"]).status_code == 403
    assert client.get("/resources", headers=staff_a["headers"]).status_code == 200


# =====================================================================
# 7. Stored XSS Remediation Static Regression Check (SEC-06)
# =====================================================================


def test_remediated_frontend_files_have_no_inline_onclick_or_dynamic_innerhtml():
    repo_root = Path(__file__).resolve().parent.parent
    remediated_files = [
        repo_root / "frontend/js/customer-notification.js",
        repo_root / "frontend/js/staff-requests.js",
        repo_root / "frontend/js/admin-requests.js",
        repo_root / "frontend/js/admin-users.js",
        repo_root / "frontend/js/admin-documentation.js",
        repo_root / "frontend/js/admin-logs.js",
        repo_root / "frontend/js/admin-resources.js",
    ]
    inline_onclick_re = re.compile(r"""onclick\s*=\s*['"]""", re.IGNORECASE)
    dynamic_innerhtml_re = re.compile(r"""\.innerHTML\s*\+?=[^;]*\$\{""", re.DOTALL)

    for js_file in remediated_files:
        content = js_file.read_text(encoding="utf-8")
        assert not inline_onclick_re.search(content), f"Found unsafe inline onclick in {js_file.name}"
        assert not dynamic_innerhtml_re.search(content), f"Found dynamic interpolation in innerHTML in {js_file.name}"
