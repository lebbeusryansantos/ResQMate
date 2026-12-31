"""
Isolated security & functional regression tests for P1-03A (User Management and
Audit Integrity: update_user fix, secure admin-assisted password resets,
working audit logging + observability, hardened user deletion, and removal of
predictable temporary password defaults).

Uses an isolated temporary SQLite database and never connects to production databases.
"""

import logging
import os
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

# Configure isolated test environment BEFORE importing backend modules
_TEST_TMP_DIR = tempfile.mkdtemp(prefix="resqmate_p1_03a_test_")
_TEST_DB_PATH = os.path.join(_TEST_TMP_DIR, "test_resqmate_p1_03a.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_PATH}"
os.environ["JWT_SECRET"] = "p1-03a-isolated-test-jwt-secret-key-at-least-32-bytes"

from backend.audit import log_audit  # noqa: E402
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
    phone_number: str = "09171234567",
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
    assert login_res.status_code == 200, f"Login failed for {email}: {login_res.text}"
    token = login_res.json()["token"]
    return {
        "user_id": user_id,
        "email": email,
        "role": role,
        "token": token,
        "headers": {"Authorization": f"Bearer {token}"},
    }


# =====================================================================
# 1. update_user Fix, Role Handling, Authorization & Validation
# =====================================================================


def test_update_user_fixes_db_role_bug_and_preserves_contract(client):
    admin = _seed_and_login(
        client,
        first_name="Admin",
        last_name="One",
        email="admin@example.com",
        password="AdminPassword123!",
        role="admin",
        phone_number="09170000001",
    )
    target = _seed_and_login(
        client,
        first_name="Juan",
        last_name="Cruz",
        email="juan@example.com",
        password="UserPassword123!",
        role="community_user",
        phone_number="09170000002",
    )

    with engine.connect() as conn:
        original_hash = conn.execute(
            text("SELECT password FROM users WHERE user_id = :uid"),
            {"uid": target["user_id"]},
        ).scalar()

    # Edit profile & promote to staff with empty password "" (matches admin-users.js payload)
    res = client.put(
        f"/users/{target['user_id']}",
        json={
            "first_name": "Juanito",
            "last_name": "Dela Cruz",
            "email": "juanito@example.com",
            "phone_number": "09170000099",
            "emergency_contact_name": "Maria Cruz",
            "emergency_contact_number": "09170000088",
            "role": "staff",
            "password": "",
        },
        headers=admin["headers"],
    )
    assert res.status_code == 200
    assert res.json() == {"message": "User updated successfully"}

    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT first_name, last_name, email, role, phone_number, password, session_token "
                "FROM users WHERE user_id = :uid"
            ),
            {"uid": target["user_id"]},
        ).fetchone()
    assert row.first_name == "Juanito"
    assert row.last_name == "Dela Cruz"
    assert row.email == "juanito@example.com"
    assert row.role == "staff"
    assert row.phone_number == "09170000099"
    # Blank password keeps existing bcrypt hash and active session intact
    assert row.password == original_hash
    assert row.session_token == target["token"]

    # Omitting role preserves existing role ("staff")
    res_keep_role = client.put(
        f"/users/{target['user_id']}",
        json={
            "first_name": "Juanito",
            "last_name": "Dela Cruz",
            "email": "juanito@example.com",
            "phone_number": "09170000099",
            "role": "",
            "password": "",
        },
        headers=admin["headers"],
    )
    assert res_keep_role.status_code == 200
    with engine.connect() as conn:
        assert (
            conn.execute(text("SELECT role FROM users WHERE user_id = :uid"), {"uid": target["user_id"]}).scalar()
            == "staff"
        )


def test_update_user_authorization_and_validation_guards(client):
    admin = _seed_and_login(
        client,
        first_name="Admin",
        last_name="One",
        email="admin@example.com",
        password="AdminPassword123!",
        role="admin",
        phone_number="09170000001",
    )
    user = _seed_and_login(
        client,
        first_name="Alice",
        last_name="User",
        email="alice@example.com",
        password="UserPassword123!",
        role="community_user",
        phone_number="09170000002",
    )
    staff = _seed_and_login(
        client,
        first_name="Staff",
        last_name="One",
        email="staff@example.com",
        password="StaffPassword123!",
        role="staff",
        phone_number="09170000003",
    )

    payload = {
        "first_name": "Alice",
        "last_name": "Updated",
        "email": "alice@example.com",
        "phone_number": "09170000002",
        "role": "admin",
        "password": "",
    }

    # Unauthenticated and non-admin callers blocked
    assert client.put(f"/users/{user['user_id']}", json=payload).status_code == 401
    assert client.put(f"/users/{user['user_id']}", json=payload, headers=user["headers"]).status_code == 403
    assert client.put(f"/users/{user['user_id']}", json=payload, headers=staff["headers"]).status_code == 403

    # Nonexistent user returns 404
    assert client.put("/users/99999", json=payload, headers=admin["headers"]).status_code == 404

    # Email containing space rejected
    assert (
        client.put(
            f"/users/{user['user_id']}",
            json={**payload, "email": "bad email@example.com"},
            headers=admin["headers"],
        ).status_code
        == 400
    )

    # Duplicate email rejected
    assert (
        client.put(
            f"/users/{user['user_id']}",
            json={**payload, "email": "staff@example.com"},
            headers=admin["headers"],
        ).status_code
        == 400
    )

    # Admin cannot remove their own admin role
    assert (
        client.put(
            f"/users/{admin['user_id']}",
            json={
                "first_name": "Admin",
                "last_name": "One",
                "email": "admin@example.com",
                "phone_number": "09170000001",
                "role": "community_user",
                "password": "",
            },
            headers=admin["headers"],
        ).status_code
        == 400
    )


# =====================================================================
# 2. Secure Administrator-Assisted Password Resets
# =====================================================================


def test_admin_password_reset_hashes_bcrypt_invalidates_session_and_clears_lockout(client):
    admin = _seed_and_login(
        client,
        first_name="Admin",
        last_name="One",
        email="admin@example.com",
        password="AdminPassword123!",
        role="admin",
        phone_number="09170000001",
    )
    user = _seed_and_login(
        client,
        first_name="Target",
        last_name="User",
        email="target@example.com",
        password="OldPassword123!",
        role="community_user",
        phone_number="09170000002",
    )

    # Confirm existing session works before reset
    assert client.get("/notifications/", headers=user["headers"]).status_code == 200

    # Simulate an active lockout on target account
    future_lock = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) + timedelta(minutes=3)
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET failed_login_attempts = 3, locked_until = :lock WHERE user_id = :uid"),
            {"lock": future_lock, "uid": user["user_id"]},
        )

    # Reject short or whitespace-only reset passwords
    for bad_pw in ("short", "        "):
        bad_res = client.put(
            f"/users/{user['user_id']}",
            json={
                "first_name": "Target",
                "last_name": "User",
                "email": "target@example.com",
                "phone_number": "09170000002",
                "role": "community_user",
                "password": bad_pw,
            },
            headers=admin["headers"],
        )
        assert bad_res.status_code == 400

    # Perform legitimate admin-assisted password reset
    new_password = "NewResetPassword456!"
    reset_res = client.put(
        f"/users/{user['user_id']}",
        json={
            "first_name": "Target",
            "last_name": "User",
            "email": "target@example.com",
            "phone_number": "09170000002",
            "role": "community_user",
            "password": new_password,
        },
        headers=admin["headers"],
    )
    assert reset_res.status_code == 200
    assert reset_res.json() == {"message": "User updated successfully"}

    # 1. Stored hash is bcrypt and lockout/session are cleared
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT password, session_token, failed_login_attempts, locked_until FROM users WHERE user_id = :uid"),
            {"uid": user["user_id"]},
        ).fetchone()
    assert row.password.startswith(("$2a$", "$2b$", "$2y$"))
    assert row.password != new_password
    assert row.session_token is None
    assert row.failed_login_attempts == 0
    assert row.locked_until is None

    # 2. Old JWT session is immediately invalid
    assert client.get("/notifications/", headers=user["headers"]).status_code == 401

    # 3. Old password fails, new password logs in immediately (lockout cleared)
    assert (
        client.post("/users/login", json={"email": "target@example.com", "password": "OldPassword123!"}).status_code
        == 401
    )
    new_login = client.post("/users/login", json={"email": "target@example.com", "password": new_password})
    assert new_login.status_code == 200
    assert "token" in new_login.json()


# =====================================================================
# 3. Audit Logging Integrity, Access Control & Failure Observability
# =====================================================================


def test_audit_logging_persists_actor_names_and_enforces_admin_access(client):
    admin = _seed_and_login(
        client,
        first_name="Elena",
        last_name="Reyes",
        email="elena.admin@example.com",
        password="AdminPassword123!",
        role="admin",
        phone_number="09170000001",
    )
    customer = _seed_and_login(
        client,
        first_name="Carlo",
        last_name="Santos",
        email="carlo@example.com",
        password="UserPassword123!",
        role="community_user",
        phone_number="09170000002",
    )
    staff = _seed_and_login(
        client,
        first_name="Dina",
        last_name="Cruz",
        email="dina@example.com",
        password="StaffPassword123!",
        role="staff",
        phone_number="09170000003",
    )

    # Create user -> update + password reset -> delete user
    secret_pw = "SuperSecretReset789!"
    create_res = client.post(
        "/users/create",
        json={
            "first_name": "Temp",
            "last_name": "Account",
            "email": "temp@example.com",
            "phone_number": "09170000010",
            "password": "TempUserPass123!",
            "role": "community_user",
        },
        headers=admin["headers"],
    )
    assert create_res.status_code == 200
    temp_id = create_res.json()["user_id"]

    update_res = client.put(
        f"/users/{temp_id}",
        json={
            "first_name": "Temp",
            "last_name": "Account",
            "email": "temp@example.com",
            "phone_number": "09170000010",
            "role": "staff",
            "password": secret_pw,
        },
        headers=admin["headers"],
    )
    assert update_res.status_code == 200

    del_res = client.delete(f"/users/{temp_id}", headers=admin["headers"])
    assert del_res.status_code == 200

    # Access restrictions on GET /audit_logs/ remain intact
    assert client.get("/audit_logs/").status_code == 401
    assert client.get("/audit_logs/", headers=customer["headers"]).status_code == 403
    assert client.get("/audit_logs/", headers=staff["headers"]).status_code == 403

    logs_res = client.get("/audit_logs/", headers=admin["headers"])
    assert logs_res.status_code == 200
    logs = logs_res.json()
    assert len(logs) == 3

    # Every record resolved actor name accurately via CONCAT_WS(first_name, last_name)
    assert all(entry["user_id"] == admin["user_id"] for entry in logs)
    assert all(entry["user_name"] == "Elena Reyes" for entry in logs)
    assert all(entry["user_role"] == "admin" for entry in logs)

    descriptions = [entry["action_description"] for entry in logs]
    assert any("created user account" in d for d in descriptions)
    assert any("reset password" in d for d in descriptions)
    assert any("deleted user account" in d for d in descriptions)
    # Plaintext password must NEVER appear in any audit description
    assert all(secret_pw not in d for d in descriptions)


def test_audit_log_failures_are_observable_in_tests(caplog):
    # Drop audit_logs table in isolated test DB to force an insert failure
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE audit_logs"))

    actor = {"user_id": 1, "role": "admin"}
    with caplog.at_level(logging.ERROR, logger="backend.audit"):
        ok = log_audit(actor, "Should fail observably")
    assert ok is False
    assert any("Audit log failed" in rec.message for rec in caplog.records)

    with pytest.raises(Exception):
        log_audit(actor, "Should raise when requested", raise_on_error=True)


# =====================================================================
# 4. User Deletion Hardening & Predictable Default Password Removal
# =====================================================================


def test_delete_user_prevents_self_deletion_rolls_back_real_fk_error_and_sanitizes_errors(client):
    admin = _seed_and_login(
        client,
        first_name="Admin",
        last_name="One",
        email="admin@example.com",
        password="AdminPassword123!",
        role="admin",
        phone_number="09170000001",
    )
    other = _seed_and_login(
        client,
        first_name="Other",
        last_name="User",
        email="other@example.com",
        password="UserPassword123!",
        role="community_user",
        phone_number="09170000002",
    )

    # Admin cannot delete their own account
    self_del = client.delete(f"/users/{admin['user_id']}", headers=admin["headers"])
    assert self_del.status_code == 400
    assert "own account" in self_del.json()["detail"].lower()

    # Non-admin denied
    assert client.delete(f"/users/{admin['user_id']}", headers=other["headers"]).status_code == 403

    # Real SQLite foreign-key constraint enforcement -> real IntegrityError + rollback
    def _enable_sqlite_fk(dbapi_conn, _connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    event.listen(engine, "connect", _enable_sqlite_fk)
    engine.dispose()
    try:
        # Insert a real child notification referencing other["user_id"]
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO notifications (user_id, title, message, is_read) "
                    "VALUES (:uid, 'Related Alert', 'Blocks user deletion via FK', 0)"
                ),
                {"uid": other["user_id"]},
            )

        fk_res = client.delete(f"/users/{other['user_id']}", headers=admin["headers"])
        assert fk_res.status_code == 409
        assert fk_res.json()["detail"] == "Cannot delete user because related records exist."
        assert "FOREIGN KEY" not in fk_res.json()["detail"]
        assert "notifications" not in fk_res.json()["detail"]

        # Confirm user still exists after rolled-back delete
        with engine.connect() as conn:
            still_exists = conn.execute(
                text("SELECT email FROM users WHERE user_id = :uid"),
                {"uid": other["user_id"]},
            ).fetchone()
        assert still_exists is not None
        assert still_exists.email == "other@example.com"

        # Verify database & connection pool remain healthy and usable for subsequent write & read operations
        follow_up_update = client.put(
            f"/users/{other['user_id']}",
            json={
                "first_name": "OtherUpdated",
                "last_name": "User",
                "email": "other@example.com",
                "phone_number": "09170000002",
                "role": "community_user",
                "password": "",
            },
            headers=admin["headers"],
        )
        assert follow_up_update.status_code == 200
        assert follow_up_update.json() == {"message": "User updated successfully"}

        with engine.connect() as conn:
            updated_name = conn.execute(
                text("SELECT first_name FROM users WHERE user_id = :uid"),
                {"uid": other["user_id"]},
            ).scalar()
        assert updated_name == "OtherUpdated"

        audit_res = client.get("/audit_logs/", headers=admin["headers"])
        assert audit_res.status_code == 200
        assert any(
            f"Admin updated user account #{other['user_id']}" in entry["action_description"]
            for entry in audit_res.json()
        )
    finally:
        event.remove(engine, "connect", _enable_sqlite_fk)
        engine.dispose()

    # Unexpected runtime exception returns sanitized 500 without leaking internal details
    with patch("backend.routes.users.engine.begin") as mock_begin:
        mock_begin.side_effect = RuntimeError("internal-db-host-10.0.0.5-crash")
        err_res = client.delete(f"/users/{other['user_id']}", headers=admin["headers"])
    assert err_res.status_code == 500
    assert err_res.json()["detail"] == "Failed to delete user."
    assert "10.0.0.5" not in err_res.json()["detail"]


def test_create_user_requires_explicit_password_and_removes_predictable_default(client):
    admin = _seed_and_login(
        client,
        first_name="Admin",
        last_name="One",
        email="admin@example.com",
        password="AdminPassword123!",
        role="admin",
        phone_number="09170000001",
    )

    # Missing password field is rejected (no ResQMate2024! fallback)
    missing_pw = client.post(
        "/users/create",
        json={
            "first_name": "NoPass",
            "last_name": "User",
            "email": "nopass@example.com",
            "phone_number": "09170000020",
            "role": "community_user",
        },
        headers=admin["headers"],
    )
    assert missing_pw.status_code == 422

    # Short or whitespace-only password rejected with 400
    for bad_pw in ("", "        ", "short"):
        res = client.post(
            "/users/create",
            json={
                "first_name": "BadPass",
                "last_name": "User",
                "email": "badpass@example.com",
                "phone_number": "09170000021",
                "password": bad_pw,
                "role": "community_user",
            },
            headers=admin["headers"],
        )
        assert res.status_code == 400

    # Email with space rejected with 400
    space_email = client.post(
        "/users/create",
        json={
            "first_name": "Bad",
            "last_name": "Email",
            "email": "bad email@example.com",
            "phone_number": "09170000022",
            "password": "ValidPassword123!",
            "role": "community_user",
        },
        headers=admin["headers"],
    )
    assert space_email.status_code == 400

    # Static regression check: predictable default password removed from backend and frontend
    repo_root = Path(__file__).resolve().parent.parent
    for rel_path in ("backend/routes/users.py", "frontend/js/admin-users.js"):
        content = (repo_root / rel_path).read_text(encoding="utf-8")
        assert "ResQMate2024!" not in content, f"Predictable default password still present in {rel_path}"


# =====================================================================
# 5. P1-03A Polish Regression Tests (Roles, Password Whitespace, None,
#    Combined Self-Demotion, and Audit Failure Resilience)
# =====================================================================


def test_update_user_none_and_omitted_password_preserve_existing_password(client):
    admin = _seed_and_login(
        client,
        first_name="Admin",
        last_name="One",
        email="admin@example.com",
        password="AdminPassword123!",
        role="admin",
        phone_number="09170000001",
    )
    target = _seed_and_login(
        client,
        first_name="Keep",
        last_name="Pass",
        email="keep@example.com",
        password="OriginalPass123!",
        role="community_user",
        phone_number="09170000002",
    )

    with engine.connect() as conn:
        original_hash = conn.execute(
            text("SELECT password FROM users WHERE user_id = :uid"),
            {"uid": target["user_id"]},
        ).scalar()

    # Case 1: explicit password: None
    res_none = client.put(
        f"/users/{target['user_id']}",
        json={
            "first_name": "KeepEdited",
            "last_name": "Pass",
            "email": "keep@example.com",
            "phone_number": "09170000002",
            "role": "community_user",
            "password": None,
        },
        headers=admin["headers"],
    )
    assert res_none.status_code == 200

    # Case 2: password field omitted completely
    res_omitted = client.put(
        f"/users/{target['user_id']}",
        json={
            "first_name": "KeepEditedAgain",
            "last_name": "Pass",
            "email": "keep@example.com",
            "phone_number": "09170000002",
            "role": "community_user",
        },
        headers=admin["headers"],
    )
    assert res_omitted.status_code == 200

    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT first_name, password, session_token FROM users WHERE user_id = :uid"),
            {"uid": target["user_id"]},
        ).fetchone()
    assert row.first_name == "KeepEditedAgain"
    assert row.password == original_hash
    assert row.session_token == target["token"]
    assert client.get("/notifications/", headers=target["headers"]).status_code == 200


def test_combined_profile_edit_and_admin_self_demotion_rejected_without_modification(client):
    admin = _seed_and_login(
        client,
        first_name="Admin",
        last_name="One",
        email="admin@example.com",
        password="AdminPassword123!",
        role="admin",
        phone_number="09170000001",
    )

    for demoted_role in ("staff", "community_user", "community", "  STAFF  "):
        res = client.put(
            f"/users/{admin['user_id']}",
            json={
                "first_name": "ChangedName",
                "last_name": "ChangedLast",
                "email": "changed_admin@example.com",
                "phone_number": "09179999999",
                "role": demoted_role,
                "password": "NewAttemptedPassword123!",
            },
            headers=admin["headers"],
        )
        assert res.status_code == 400
        assert "own admin role" in res.json()["detail"].lower()

    # Confirm zero profile or role modifications occurred
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT first_name, last_name, email, phone_number, role, session_token FROM users WHERE user_id = :uid"),
            {"uid": admin["user_id"]},
        ).fetchone()
    assert row.first_name == "Admin"
    assert row.last_name == "One"
    assert row.email == "admin@example.com"
    assert row.phone_number == "09170000001"
    assert row.role == "admin"
    assert row.session_token == admin["token"]


def test_padded_short_passwords_rejected_and_valid_password_not_trimmed(client):
    admin = _seed_and_login(
        client,
        first_name="Admin",
        last_name="One",
        email="admin@example.com",
        password="AdminPassword123!",
        role="admin",
        phone_number="09170000001",
    )
    target = _seed_and_login(
        client,
        first_name="Pad",
        last_name="Target",
        email="padtarget@example.com",
        password="OriginalPass123!",
        role="community_user",
        phone_number="09170000002",
    )

    padded_short_passwords = [
        "   abc  ",
        "a b c d e f g",
        "\t 1234567 \n",
        "        ",
    ]

    for bad_pw in padded_short_passwords:
        create_res = client.post(
            "/users/create",
            json={
                "first_name": "Bad",
                "last_name": "Pad",
                "email": "badpad@example.com",
                "phone_number": "09170000030",
                "password": bad_pw,
                "role": "community_user",
            },
            headers=admin["headers"],
        )
        assert create_res.status_code == 400

        update_res = client.put(
            f"/users/{target['user_id']}",
            json={
                "first_name": "Pad",
                "last_name": "Target",
                "email": "padtarget@example.com",
                "phone_number": "09170000002",
                "role": "community_user",
                "password": bad_pw,
            },
            headers=admin["headers"],
        )
        assert update_res.status_code == 400

    # Valid password containing leading/trailing spaces is hashed verbatim (NOT trimmed)
    spaced_valid_pw = "  KeepSpaces123!  "
    create_spaced = client.post(
        "/users/create",
        json={
            "first_name": "Spaced",
            "last_name": "Pass",
            "email": "spaced@example.com",
            "phone_number": "09170000031",
            "password": spaced_valid_pw,
            "role": "community_user",
        },
        headers=admin["headers"],
    )
    assert create_spaced.status_code == 200
    assert (
        client.post("/users/login", json={"email": "spaced@example.com", "password": "KeepSpaces123!"}).status_code
        == 401
    )
    assert (
        client.post("/users/login", json={"email": "spaced@example.com", "password": spaced_valid_pw}).status_code
        == 200
    )

    reset_spaced_pw = "  ResetSpaces456!  "
    update_spaced = client.put(
        f"/users/{target['user_id']}",
        json={
            "first_name": "Pad",
            "last_name": "Target",
            "email": "padtarget@example.com",
            "phone_number": "09170000002",
            "role": "community_user",
            "password": reset_spaced_pw,
        },
        headers=admin["headers"],
    )
    assert update_spaced.status_code == 200
    assert (
        client.post("/users/login", json={"email": "padtarget@example.com", "password": "ResetSpaces456!"}).status_code
        == 401
    )
    assert (
        client.post("/users/login", json={"email": "padtarget@example.com", "password": reset_spaced_pw}).status_code
        == 200
    )


def test_unsupported_roles_explicitly_rejected_on_create_and_update(client):
    admin = _seed_and_login(
        client,
        first_name="Admin",
        last_name="One",
        email="admin@example.com",
        password="AdminPassword123!",
        role="admin",
        phone_number="09170000001",
    )
    target = _seed_and_login(
        client,
        first_name="Role",
        last_name="Target",
        email="roletarget@example.com",
        password="UserPassword123!",
        role="community_user",
        phone_number="09170000002",
    )

    for invalid_role in ("superadmin", "owner", "invalid_role", "root"):
        create_res = client.post(
            "/users/create",
            json={
                "first_name": "Bad",
                "last_name": "Role",
                "email": f"{invalid_role}@example.com",
                "phone_number": "09170000040",
                "password": "ValidPassword123!",
                "role": invalid_role,
            },
            headers=admin["headers"],
        )
        assert create_res.status_code == 400
        assert "unsupported role" in create_res.json()["detail"].lower()

        update_res = client.put(
            f"/users/{target['user_id']}",
            json={
                "first_name": "Role",
                "last_name": "Target",
                "email": "roletarget@example.com",
                "phone_number": "09170000002",
                "role": invalid_role,
                "password": "",
            },
            headers=admin["headers"],
        )
        assert update_res.status_code == 400
        assert "unsupported role" in update_res.json()["detail"].lower()

    # Empty role on create_user is rejected with 400
    empty_create_role = client.post(
        "/users/create",
        json={
            "first_name": "Empty",
            "last_name": "Role",
            "email": "emptyrole@example.com",
            "phone_number": "09170000041",
            "password": "ValidPassword123!",
            "role": "   ",
        },
        headers=admin["headers"],
    )
    assert empty_create_role.status_code == 400

    # Confirm no invalid user was created and target role remained untouched
    with engine.connect() as conn:
        count_invalid = conn.execute(
            text("SELECT COUNT(*) FROM users WHERE email IN ('superadmin@example.com', 'emptyrole@example.com')")
        ).scalar()
        target_role = conn.execute(
            text("SELECT role FROM users WHERE user_id = :uid"),
            {"uid": target["user_id"]},
        ).scalar()
    assert count_invalid == 0
    assert target_role == "community_user"

    # Supported roles with mixed case/whitespace normalize cleanly
    norm_res = client.put(
        f"/users/{target['user_id']}",
        json={
            "first_name": "Role",
            "last_name": "Target",
            "email": "roletarget@example.com",
            "phone_number": "09170000002",
            "role": "  Staff  ",
            "password": "",
        },
        headers=admin["headers"],
    )
    assert norm_res.status_code == 200
    with engine.connect() as conn:
        assert (
            conn.execute(text("SELECT role FROM users WHERE user_id = :uid"), {"uid": target["user_id"]}).scalar()
            == "staff"
        )


def test_audit_failure_does_not_break_user_update_and_logs_error(client, caplog):
    admin = _seed_and_login(
        client,
        first_name="Admin",
        last_name="One",
        email="admin@example.com",
        password="AdminPassword123!",
        role="admin",
        phone_number="09170000001",
    )
    target = _seed_and_login(
        client,
        first_name="Audit",
        last_name="Target",
        email="audittarget@example.com",
        password="UserPassword123!",
        role="community_user",
        phone_number="09170000002",
    )

    # Drop audit_logs table to simulate an audit storage failure during a real endpoint update
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE audit_logs"))

    with caplog.at_level(logging.ERROR, logger="backend.audit"):
        res = client.put(
            f"/users/{target['user_id']}",
            json={
                "first_name": "AuditUpdated",
                "last_name": "Target",
                "email": "audittarget@example.com",
                "phone_number": "09170000002",
                "role": "staff",
                "password": "",
            },
            headers=admin["headers"],
        )

    assert res.status_code == 200
    assert res.json() == {"message": "User updated successfully"}
    assert any("Audit log failed" in rec.message for rec in caplog.records)

    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT first_name, role FROM users WHERE user_id = :uid"),
            {"uid": target["user_id"]},
        ).fetchone()
    assert row.first_name == "AuditUpdated"
    assert row.role == "staff"

