"""
Isolated security & data-integrity regression tests for P1-03B-03
(Distribution & Resource Stock Integrity).

Enables SQLite PRAGMA foreign_keys=ON and uses an isolated temporary SQLite DB.
Note: SQLite tests validate query logic and local serialization, not MySQL 8 InnoDB
row-level concurrency behavior (which requires separate staging verification).
"""

import logging
import os
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

# Configure isolated test environment BEFORE importing backend modules
_TEST_TMP_DIR = tempfile.mkdtemp(prefix="resqmate_p1_03b_inv_test_")
_TEST_DB_PATH = os.path.join(_TEST_TMP_DIR, "test_resqmate_p1_03b_inv.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_PATH}"
os.environ["JWT_SECRET"] = "p1-03b-inventory-isolated-test-jwt-secret-at-least-32-bytes"

from backend.database import Base, engine  # noqa: E402
from backend.main import app  # noqa: E402
from backend.routes.users import pwd_context  # noqa: E402

assert str(engine.url).startswith("sqlite:///") and _TEST_TMP_DIR in str(engine.url), (
    f"Refusing to run tests against non-isolated database: {engine.url}"
)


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
    # Temporarily disable FK during metadata drop_all so tables drop cleanly in any order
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


def _seed_actors(client: TestClient) -> tuple[dict, dict, dict]:
    admin = _seed_and_login(
        client,
        first_name="Admin",
        last_name="Boss",
        email="admin@example.com",
        password="AdminPassword123!",
        role="admin",
        phone_number="09170000301",
    )
    staff = _seed_and_login(
        client,
        first_name="Field",
        last_name="Staff",
        email="staff@example.com",
        password="StaffPassword123!",
        role="staff",
        phone_number="09170000302",
    )
    customer = _seed_and_login(
        client,
        first_name="Local",
        last_name="Resident",
        email="resident@example.com",
        password="UserPassword123!",
        role="community_user",
        phone_number="09170000303",
    )
    return admin, staff, customer


def _create_request(client: TestClient, customer: dict) -> int:
    res = client.post(
        "/requests/create",
        json={
            "assistance_type": "Food",
            "barangay": "Brgy. Dos",
            "city": "Pasig City",
            "province": "Metro Manila",
            "region": "NCR",
            "request_details": "Household requires emergency food and clean water relief packages immediately.",
            "priority": "High",
            "calamity_type": "Flood",
            "specific_address": "45 River Rd.",
            "requested_items_summary": "Food: 5 packs",
        },
        headers=customer["headers"],
    )
    assert res.status_code == 200
    return res.json()["request_id"]


def _create_resource(client: TestClient, admin: dict, name: str, qty: int, max_stock: int) -> int:
    res = client.post(
        "/resources/create",
        params={
            "resource_name": name,
            "category": "Food",
            "quantity_available": qty,
            "max_stock": max_stock,
            "unit": "pack",
            "location": "QC Warehouse",
        },
        headers=admin["headers"],
    )
    assert res.status_code == 200
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT resource_id FROM resources WHERE resource_name = :name ORDER BY resource_id DESC LIMIT 1"),
            {"name": name},
        ).scalar()


def _get_qty(resource_id: int) -> int:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT quantity_available FROM resources WHERE resource_id = :rid"),
            {"rid": resource_id},
        ).scalar()


# =====================================================================
# 1. Resource Stock Validation & FK-Safe Deletion
# =====================================================================


def test_resource_create_and_update_enforce_stock_and_name_invariants(client):
    admin, _, _ = _seed_actors(client)

    # Blank / whitespace resource name rejected
    for bad_name in ("", "   "):
        res = client.post(
            "/resources/create",
            params={"resource_name": bad_name, "quantity_available": 10, "max_stock": 50},
            headers=admin["headers"],
        )
        assert res.status_code == 400

    # Negative available quantity rejected
    assert (
        client.post(
            "/resources/create",
            params={"resource_name": "Rice", "quantity_available": -1, "max_stock": 50},
            headers=admin["headers"],
        ).status_code
        == 400
    )

    # Zero or negative max_stock rejected
    for bad_max in (0, -10):
        assert (
            client.post(
                "/resources/create",
                params={"resource_name": "Rice", "quantity_available": 0, "max_stock": bad_max},
                headers=admin["headers"],
            ).status_code
            == 400
        )

    # quantity_available > max_stock rejected
    assert (
        client.post(
            "/resources/create",
            params={"resource_name": "Rice", "quantity_available": 51, "max_stock": 50},
            headers=admin["headers"],
        ).status_code
        == 400
    )

    # Valid boundary values (0 and == max_stock) accepted
    r0 = _create_resource(client, admin, "ZeroStock", 0, 1)
    r_full = _create_resource(client, admin, "FullStock", 50, 50)
    assert _get_qty(r0) == 0
    assert _get_qty(r_full) == 50

    # Update rejects negative qty, invalid max_stock, and reducing max_stock below available qty
    for bad_params in (
        {"resource_name": "   ", "category": "Food", "quantity_available": 10, "max_stock": 50, "unit": "pack"},
        {"resource_name": "FullStock", "category": "Food", "quantity_available": -5, "max_stock": 50, "unit": "pack"},
        {"resource_name": "FullStock", "category": "Food", "quantity_available": 0, "max_stock": 0, "unit": "pack"},
        {"resource_name": "FullStock", "category": "Food", "quantity_available": 50, "max_stock": 40, "unit": "pack"},
    ):
        upd = client.put(f"/resources/{r_full}", params=bad_params, headers=admin["headers"])
        assert upd.status_code == 400

    # Confirm DB unchanged after rejected updates
    assert _get_qty(r_full) == 50


def test_resource_delete_blocked_with_409_when_referenced_by_distribution(client):
    admin, staff, customer = _seed_actors(client)
    req_id = _create_request(client, customer)
    res_id = _create_resource(client, admin, "Water Jugs", 20, 50)
    unused_res_id = _create_resource(client, admin, "Unused Tarps", 10, 20)

    dist_res = client.post(
        "/distributions/create",
        params={"request_id": req_id, "resource_id": res_id, "staff_id": staff["user_id"], "quantity_given": 5},
        headers=admin["headers"],
    )
    assert dist_res.status_code == 200

    # Referenced resource cannot be deleted (sanitized 409, resource preserved)
    blocked = client.delete(f"/resources/{res_id}", headers=admin["headers"])
    assert blocked.status_code == 409
    assert "existing distributions" in blocked.json()["detail"].lower()
    assert "FOREIGN KEY" not in blocked.json()["detail"]
    assert _get_qty(res_id) == 15

    # Unreferenced resource deletes cleanly and writes audit log
    deleted = client.delete(f"/resources/{unused_res_id}", headers=admin["headers"])
    assert deleted.status_code == 200
    logs = client.get("/audit_logs/", headers=admin["headers"]).json()
    assert any(f"deleted inventory resource ID #{unused_res_id}" in entry["action_description"] for entry in logs)


# =====================================================================
# 2. Distribution Validation, Stock Math, Concurrency & Audit
# =====================================================================


def test_distribution_create_validation_guards_and_rollback(client):
    admin, staff, customer = _seed_actors(client)
    req_id = _create_request(client, customer)
    res_id = _create_resource(client, admin, "Canned Goods", 10, 50)

    # Zero and negative quantity rejected
    for bad_qty in (0, -5):
        r = client.post(
            "/distributions/create",
            params={"request_id": req_id, "resource_id": res_id, "staff_id": staff["user_id"], "quantity_given": bad_qty},
            headers=admin["headers"],
        )
        assert r.status_code == 400

    # Nonexistent request rejected (404)
    assert (
        client.post(
            "/distributions/create",
            params={"request_id": 99999, "resource_id": res_id, "staff_id": staff["user_id"], "quantity_given": 2},
            headers=admin["headers"],
        ).status_code
        == 404
    )

    # Nonexistent staff rejected (404) and non-staff roles rejected (400)
    assert (
        client.post(
            "/distributions/create",
            params={"request_id": req_id, "resource_id": res_id, "staff_id": 99999, "quantity_given": 2},
            headers=admin["headers"],
        ).status_code
        == 404
    )
    for non_staff_id in (customer["user_id"], admin["user_id"]):
        r = client.post(
            "/distributions/create",
            params={"request_id": req_id, "resource_id": res_id, "staff_id": non_staff_id, "quantity_given": 2},
            headers=admin["headers"],
        )
        assert r.status_code == 400
        assert "staff role" in r.json()["detail"].lower()

    # Nonexistent resource rejected (404)
    assert (
        client.post(
            "/distributions/create",
            params={"request_id": req_id, "resource_id": 99999, "staff_id": staff["user_id"], "quantity_given": 2},
            headers=admin["headers"],
        ).status_code
        == 404
    )

    # Insufficient stock rejected (400)
    assert (
        client.post(
            "/distributions/create",
            params={"request_id": req_id, "resource_id": res_id, "staff_id": staff["user_id"], "quantity_given": 11},
            headers=admin["headers"],
        ).status_code
        == 400
    )

    # Terminal / locked request statuses rejected (400)
    for locked_status in ("completed", "rejected", "cancelled", "awaiting_verification"):
        locked_req = _create_request(client, customer)
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE assistance_requests SET status = :st WHERE request_id = :rid"),
                {"st": locked_status, "rid": locked_req},
            )
        r = client.post(
            "/distributions/create",
            params={"request_id": locked_req, "resource_id": res_id, "staff_id": staff["user_id"], "quantity_given": 2},
            headers=admin["headers"],
        )
        assert r.status_code == 400

    # Stock remains completely untouched after all failed attempts
    assert _get_qty(res_id) == 10

    # Valid distribution succeeds and decrements stock + sets request processing
    ok = client.post(
        "/distributions/create",
        params={"request_id": req_id, "resource_id": res_id, "staff_id": staff["user_id"], "quantity_given": 4},
        headers=admin["headers"],
    )
    assert ok.status_code == 200
    assert _get_qty(res_id) == 6
    with engine.connect() as conn:
        req_status = conn.execute(
            text("SELECT status FROM assistance_requests WHERE request_id = :rid"),
            {"rid": req_id},
        ).scalar()
    assert req_status == "processing"


def test_distribution_update_same_resource_changed_resource_and_audit(client):
    admin, staff, customer = _seed_actors(client)
    req_id = _create_request(client, customer)
    res_a = _create_resource(client, admin, "Food Pack A", 20, 50)
    res_b = _create_resource(client, admin, "Water Pack B", 15, 50)

    assert (
        client.post(
            "/distributions/create",
            params={"request_id": req_id, "resource_id": res_a, "staff_id": staff["user_id"], "quantity_given": 8},
            headers=admin["headers"],
        ).status_code
        == 200
    )
    assert _get_qty(res_a) == 12
    dist_id = client.get("/distributions/", headers=admin["headers"]).json()[0]["distribution_id"]

    # Reject zero/negative qty, non-staff, nonexistent request/resource, or insufficient stock on update
    for bad_params, expected_code in [
        ({"request_id": req_id, "resource_id": res_a, "staff_id": staff["user_id"], "quantity_given": 0}, 400),
        ({"request_id": req_id, "resource_id": res_a, "staff_id": staff["user_id"], "quantity_given": -10}, 400),
        ({"request_id": req_id, "resource_id": res_a, "staff_id": customer["user_id"], "quantity_given": 5}, 400),
        ({"request_id": 99999, "resource_id": res_a, "staff_id": staff["user_id"], "quantity_given": 5}, 404),
        ({"request_id": req_id, "resource_id": 99999, "staff_id": staff["user_id"], "quantity_given": 5}, 404),
        # Total available for res_a is 12 + 8 = 20, so 21 must fail and roll back cleanly
        ({"request_id": req_id, "resource_id": res_a, "staff_id": staff["user_id"], "quantity_given": 21}, 400),
        # res_b only has 15, so switching to res_b with 16 must fail and leave BOTH resources untouched
        ({"request_id": req_id, "resource_id": res_b, "staff_id": staff["user_id"], "quantity_given": 16}, 400),
    ]:
        r = client.put(f"/distributions/{dist_id}", params=bad_params, headers=admin["headers"])
        assert r.status_code == expected_code

    assert _get_qty(res_a) == 12
    assert _get_qty(res_b) == 15

    # Valid same-resource increase (8 -> 14: delta +6, stock 12 -> 6)
    up1 = client.put(
        f"/distributions/{dist_id}",
        params={"request_id": req_id, "resource_id": res_a, "staff_id": staff["user_id"], "quantity_given": 14},
        headers=admin["headers"],
    )
    assert up1.status_code == 200
    assert _get_qty(res_a) == 6

    # Valid same-resource decrease (14 -> 5: restore 9, stock 6 -> 15)
    up2 = client.put(
        f"/distributions/{dist_id}",
        params={"request_id": req_id, "resource_id": res_a, "staff_id": staff["user_id"], "quantity_given": 5},
        headers=admin["headers"],
    )
    assert up2.status_code == 200
    assert _get_qty(res_a) == 15

    # Valid resource switch (res_a qty 5 -> res_b qty 7: res_a 15 -> 20, res_b 15 -> 8)
    up3 = client.put(
        f"/distributions/{dist_id}",
        params={"request_id": req_id, "resource_id": res_b, "staff_id": staff["user_id"], "quantity_given": 7},
        headers=admin["headers"],
    )
    assert up3.status_code == 200
    assert _get_qty(res_a) == 20
    assert _get_qty(res_b) == 8

    # Confirm audit entries created for updates
    logs = client.get("/audit_logs/", headers=admin["headers"]).json()
    assert any(f"Admin updated distribution #{dist_id}" in entry["action_description"] for entry in logs)


def test_distribution_delete_restores_stock_once_preserves_over_max_and_audits(client, caplog):
    admin, staff, customer = _seed_actors(client)
    req_id = _create_request(client, customer)
    res_id = _create_resource(client, admin, "Medical Kit", 10, 10)

    assert (
        client.post(
            "/distributions/create",
            params={"request_id": req_id, "resource_id": res_id, "staff_id": staff["user_id"], "quantity_given": 6},
            headers=admin["headers"],
        ).status_code
        == 200
    )
    assert _get_qty(res_id) == 4
    dist_id = client.get("/distributions/", headers=admin["headers"]).json()[0]["distribution_id"]

    # Admin lowers max_stock to 8 while qty is 4 (valid under resource invariant)
    assert (
        client.put(
            f"/resources/{res_id}",
            params={
                "resource_name": "Medical Kit",
                "category": "Medicine",
                "quantity_available": 4,
                "max_stock": 8,
                "unit": "kit",
                "location": "QC Warehouse",
            },
            headers=admin["headers"],
        ).status_code
        == 200
    )

    # Deleting the distribution restores all 6 units -> 10 (> max_stock 8); full inventory preserved & reported
    with caplog.at_level(logging.WARNING, logger="backend.routes.distribution"):
        del1 = client.delete(f"/distributions/{dist_id}", headers=admin["headers"])
    assert del1.status_code == 200
    assert del1.json()["quantity_restored"] == 6
    assert "warning" in del1.json()
    assert _get_qty(res_id) == 10
    assert any("exceeds max_stock" in rec.message for rec in caplog.records)

    # Second deletion returns 404 and does NOT restore stock again
    del2 = client.delete(f"/distributions/{dist_id}", headers=admin["headers"])
    assert del2.status_code == 404
    assert _get_qty(res_id) == 10

    # Audit log records deletion
    logs = client.get("/audit_logs/", headers=admin["headers"]).json()
    assert any(f"Admin deleted distribution #{dist_id}" in entry["action_description"] for entry in logs)


def test_concurrent_distribution_deletes_do_not_double_restore_stock_sqlite(client):
    admin, staff, customer = _seed_actors(client)
    req_id = _create_request(client, customer)
    res_id = _create_resource(client, admin, "Blankets", 10, 50)

    assert (
        client.post(
            "/distributions/create",
            params={"request_id": req_id, "resource_id": res_id, "staff_id": staff["user_id"], "quantity_given": 4},
            headers=admin["headers"],
        ).status_code
        == 200
    )
    dist_id = client.get("/distributions/", headers=admin["headers"]).json()[0]["distribution_id"]
    assert _get_qty(res_id) == 6

    def _do_delete():
        return client.delete(f"/distributions/{dist_id}", headers=admin["headers"]).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(f.result() for f in [pool.submit(_do_delete), pool.submit(_do_delete)])

    assert statuses == [200, 404]
    assert _get_qty(res_id) == 10


def test_concurrent_distribution_creation_against_limited_stock_sqlite(client):
    """Verify atomic stock deduction under concurrent creates in SQLite (MySQL InnoDB still requires staging verification)."""
    admin, staff, customer = _seed_actors(client)
    req_1 = _create_request(client, customer)
    req_2 = _create_request(client, customer)
    res_id = _create_resource(client, admin, "Limited Rice", 10, 50)

    def _create(req_id: int) -> int:
        return client.post(
            "/distributions/create",
            params={
                "request_id": req_id,
                "resource_id": res_id,
                "staff_id": staff["user_id"],
                "quantity_given": 6,
            },
            headers=admin["headers"],
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(f.result() for f in [pool.submit(_create, req_1), pool.submit(_create, req_2)])

    assert statuses == [200, 400]
    assert _get_qty(res_id) == 4
    with engine.connect() as conn:
        dist_count = conn.execute(
            text("SELECT COUNT(*) FROM distributions WHERE resource_id = :rid"),
            {"rid": res_id},
        ).scalar()
    assert dist_count == 1


def test_distribution_update_and_delete_block_terminal_and_locked_requests(client):
    admin, staff, customer = _seed_actors(client)
    req_active = _create_request(client, customer)
    req_other_active = _create_request(client, customer)
    res_id = _create_resource(client, admin, "Hygiene Kits", 30, 50)

    assert (
        client.post(
            "/distributions/create",
            params={"request_id": req_active, "resource_id": res_id, "staff_id": staff["user_id"], "quantity_given": 5},
            headers=admin["headers"],
        ).status_code
        == 200
    )
    dist_id = client.get("/distributions/", headers=admin["headers"]).json()[0]["distribution_id"]
    assert _get_qty(res_id) == 25

    # Reassigning to a terminal/locked request is rejected (400) and leaves DB unchanged
    for locked_status in ("completed", "rejected", "cancelled", "awaiting_verification"):
        terminal_req = _create_request(client, customer)
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE assistance_requests SET status = :st WHERE request_id = :rid"),
                {"st": locked_status, "rid": terminal_req},
            )
        reassign_res = client.put(
            f"/distributions/{dist_id}",
            params={
                "request_id": terminal_req,
                "resource_id": res_id,
                "staff_id": staff["user_id"],
                "quantity_given": 6,
            },
            headers=admin["headers"],
        )
        assert reassign_res.status_code == 400
    assert _get_qty(res_id) == 25

    # Mutating a distribution whose own request moved to a terminal/locked status is rejected (400)
    for locked_status in ("completed", "rejected", "cancelled", "awaiting_verification"):
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE assistance_requests SET status = :st WHERE request_id = :rid"),
                {"st": locked_status, "rid": req_active},
            )
        upd_locked = client.put(
            f"/distributions/{dist_id}",
            params={
                "request_id": req_active,
                "resource_id": res_id,
                "staff_id": staff["user_id"],
                "quantity_given": 4,
            },
            headers=admin["headers"],
        )
        assert upd_locked.status_code == 400

        # Also rejected when attempting to move it off the locked request onto another active request
        move_off = client.put(
            f"/distributions/{dist_id}",
            params={
                "request_id": req_other_active,
                "resource_id": res_id,
                "staff_id": staff["user_id"],
                "quantity_given": 5,
            },
            headers=admin["headers"],
        )
        assert move_off.status_code == 400

    # Deleting a distribution belonging to a completed OR awaiting_verification request is blocked (400)
    for protected_status in ("completed", "awaiting_verification"):
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE assistance_requests SET status = :st WHERE request_id = :rid"),
                {"st": protected_status, "rid": req_active},
            )
        del_blocked = client.delete(f"/distributions/{dist_id}", headers=admin["headers"])
        assert del_blocked.status_code == 400
        assert _get_qty(res_id) == 25
        with engine.connect() as conn:
            still_there = conn.execute(
                text("SELECT COUNT(*) FROM distributions WHERE distribution_id = :did"),
                {"did": dist_id},
            ).scalar()
        assert still_there == 1


def test_distribution_update_delta_zero_reassignment_and_over_max_restoration_warnings(client, caplog):
    admin, staff, customer = _seed_actors(client)
    staff_2 = _seed_and_login(
        client,
        first_name="Second",
        last_name="Staff",
        email="staff2@example.com",
        password="StaffPassword123!",
        role="staff",
        phone_number="09170000309",
    )
    req_1 = _create_request(client, customer)
    req_2 = _create_request(client, customer)
    res_a = _create_resource(client, admin, "Food A", 10, 10)
    res_b = _create_resource(client, admin, "Water B", 20, 20)

    assert (
        client.post(
            "/distributions/create",
            params={"request_id": req_1, "resource_id": res_a, "staff_id": staff["user_id"], "quantity_given": 6},
            headers=admin["headers"],
        ).status_code
        == 200
    )
    dist_id = client.get("/distributions/", headers=admin["headers"]).json()[0]["distribution_id"]
    assert _get_qty(res_a) == 4

    # 1. Same-resource update with delta == 0 (only changing staff_id and request_id) leaves stock untouched
    delta_zero = client.put(
        f"/distributions/{dist_id}",
        params={"request_id": req_2, "resource_id": res_a, "staff_id": staff_2["user_id"], "quantity_given": 6},
        headers=admin["headers"],
    )
    assert delta_zero.status_code == 200
    assert _get_qty(res_a) == 4
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT request_id, staff_id, quantity_given FROM distributions WHERE distribution_id = :did"),
            {"did": dist_id},
        ).fetchone()
    assert (row.request_id, row.staff_id, row.quantity_given) == (req_2, staff_2["user_id"], 6)

    # Reassign back from higher ID (req_2) to lower ID (req_1) to exercise descending->sorted lock order
    reassign_back = client.put(
        f"/distributions/{dist_id}",
        params={"request_id": req_1, "resource_id": res_a, "staff_id": staff["user_id"], "quantity_given": 6},
        headers=admin["headers"],
    )
    assert reassign_back.status_code == 200

    # Lower res_a max_stock to 5 while quantity_available is 4
    assert (
        client.put(
            f"/resources/{res_a}",
            params={
                "resource_name": "Food A",
                "category": "Food",
                "quantity_available": 4,
                "max_stock": 5,
                "unit": "pack",
                "location": "QC Warehouse",
            },
            headers=admin["headers"],
        ).status_code
        == 200
    )

    # 2. Stock decrease during update (6 -> 4 restores 2 => 4+2=6 > max_stock 5): preserves full stock & warns
    with caplog.at_level(logging.WARNING, logger="backend.routes.distribution"):
        dec_res = client.put(
            f"/distributions/{dist_id}",
            params={"request_id": req_1, "resource_id": res_a, "staff_id": staff["user_id"], "quantity_given": 4},
            headers=admin["headers"],
        )
    assert dec_res.status_code == 200
    assert "warning" in dec_res.json()
    assert _get_qty(res_a) == 6

    # 3. Resource switch (res_a qty 4 -> res_b qty 5): res_a restores +4 => 10 (> max_stock 5), preserved & warns
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="backend.routes.distribution"):
        switch_res = client.put(
            f"/distributions/{dist_id}",
            params={"request_id": req_1, "resource_id": res_b, "staff_id": staff["user_id"], "quantity_given": 5},
            headers=admin["headers"],
        )
    assert switch_res.status_code == 200
    assert "warning" in switch_res.json()
    assert _get_qty(res_a) == 10
    assert _get_qty(res_b) == 15


def test_distribution_mid_transaction_rollbacks_restore_stock_on_insert_or_update_failure(client):
    admin, staff, customer = _seed_actors(client)
    req_id = _create_request(client, customer)
    res_a = _create_resource(client, admin, "Rollback Food", 20, 50)
    res_b = _create_resource(client, admin, "Rollback Water", 20, 50)

    # 1. Force failure on INSERT INTO distributions after stock deduction via SQLite trigger
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TRIGGER fail_dist_insert
                BEFORE INSERT ON distributions
                BEGIN
                    SELECT RAISE(ABORT, 'simulated insert failure');
                END;
                """
            )
        )

    with pytest.raises(Exception):
        client.post(
            "/distributions/create",
            params={"request_id": req_id, "resource_id": res_a, "staff_id": staff["user_id"], "quantity_given": 7},
            headers=admin["headers"],
        )

    with engine.begin() as conn:
        conn.execute(text("DROP TRIGGER fail_dist_insert"))

    # Stock deduction was rolled back completely
    assert _get_qty(res_a) == 20

    # Create a real distribution, then force failure on UPDATE distributions after resource switch
    assert (
        client.post(
            "/distributions/create",
            params={"request_id": req_id, "resource_id": res_a, "staff_id": staff["user_id"], "quantity_given": 5},
            headers=admin["headers"],
        ).status_code
        == 200
    )
    dist_id = client.get("/distributions/", headers=admin["headers"]).json()[0]["distribution_id"]
    assert _get_qty(res_a) == 15

    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TRIGGER fail_dist_update
                BEFORE UPDATE ON distributions
                BEGIN
                    SELECT RAISE(ABORT, 'simulated update failure');
                END;
                """
            )
        )

    with pytest.raises(Exception):
        client.put(
            f"/distributions/{dist_id}",
            params={"request_id": req_id, "resource_id": res_b, "staff_id": staff["user_id"], "quantity_given": 8},
            headers=admin["headers"],
        )

    with engine.begin() as conn:
        conn.execute(text("DROP TRIGGER fail_dist_update"))

    # Both resources and distribution row rolled back completely
    assert _get_qty(res_a) == 15
    assert _get_qty(res_b) == 20
    with engine.connect() as conn:
        dist_row = conn.execute(
            text("SELECT resource_id, quantity_given FROM distributions WHERE distribution_id = :did"),
            {"did": dist_id},
        ).fetchone()
    assert (dist_row.resource_id, dist_row.quantity_given) == (res_a, 5)


def test_resource_delete_real_fk_integrity_error_fallback_and_rbac_and_404s(client):
    admin, staff, customer = _seed_actors(client)
    req_id = _create_request(client, customer)
    res_id = _create_resource(client, admin, "FK Guard Resource", 15, 50)

    assert (
        client.post(
            "/distributions/create",
            params={"request_id": req_id, "resource_id": res_id, "staff_id": staff["user_id"], "quantity_given": 3},
            headers=admin["headers"],
        ).status_code
        == 200
    )

    # Exercise real SQLite FK IntegrityError fallback by simulating a race where a child row
    # is inserted right before DELETE FROM resources (using a trigger-free direct check bypass:
    # wrap Conn.execute on the SELECT 1 FROM distributions pre-check only, letting real SQLite FK fire)
    from sqlalchemy.engine import Connection

    original_execute = Connection.execute

    def _simulate_race_execute(self, statement, *args, **kwargs):
        sql = str(statement)
        if "SELECT 1 FROM distributions WHERE resource_id" in sql:
            return original_execute(self, text("SELECT 1 WHERE 0"))
        return original_execute(self, statement, *args, **kwargs)

    from unittest.mock import patch

    with patch.object(Connection, "execute", _simulate_race_execute):
        fk_res = client.delete(f"/resources/{res_id}", headers=admin["headers"])
    assert fk_res.status_code == 409
    assert "existing distributions" in fk_res.json()["detail"].lower()
    assert "FOREIGN KEY" not in fk_res.json()["detail"]
    # Database remains healthy after rollback
    assert _get_qty(res_id) == 12

    # Nonexistent IDs return 404
    assert (
        client.put(
            "/resources/99999",
            params={
                "resource_name": "Ghost",
                "category": "Food",
                "quantity_available": 5,
                "max_stock": 10,
                "unit": "pack",
            },
            headers=admin["headers"],
        ).status_code
        == 404
    )
    assert client.delete("/resources/99999", headers=admin["headers"]).status_code == 404
    assert (
        client.put(
            "/distributions/99999",
            params={"request_id": req_id, "resource_id": res_id, "staff_id": staff["user_id"], "quantity_given": 1},
            headers=admin["headers"],
        ).status_code
        == 404
    )
    assert client.delete("/distributions/99999", headers=admin["headers"]).status_code == 404

    # Authorization checks (401 unauthenticated, 403 customer & staff) on resource & distribution mutations
    for headers, expected in [(None, 401), (customer["headers"], 403), (staff["headers"], 403)]:
        kw = {"headers": headers} if headers else {}
        assert (
            client.post(
                "/resources/create",
                params={"resource_name": "Unauth", "quantity_available": 1, "max_stock": 10},
                **kw,
            ).status_code
            == expected
        )
        assert (
            client.put(
                f"/resources/{res_id}",
                params={
                    "resource_name": "Unauth",
                    "category": "Food",
                    "quantity_available": 1,
                    "max_stock": 10,
                    "unit": "pack",
                },
                **kw,
            ).status_code
            == expected
        )
        assert client.delete(f"/resources/{res_id}", **kw).status_code == expected
        assert (
            client.post(
                "/distributions/create",
                params={"request_id": req_id, "resource_id": res_id, "staff_id": staff["user_id"], "quantity_given": 1},
                **kw,
            ).status_code
            == expected
        )
        assert (
            client.put(
                "/distributions/1",
                params={"request_id": req_id, "resource_id": res_id, "staff_id": staff["user_id"], "quantity_given": 1},
                **kw,
            ).status_code
            == expected
        )
        assert client.delete("/distributions/1", **kw).status_code == expected

