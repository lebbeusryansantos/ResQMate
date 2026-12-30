"""
Isolated security regression tests for P1-02 (Authentication Internals Hardening:
JWT secret validation, centralized JWT signing/verification, subject binding,
bcrypt-only password verification, stdout hash hygiene, atomic account lockout,
and frontend token-logging removal).

Uses an isolated temporary SQLite database and never connects to production databases.
"""

import os
import re
import shutil
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

# Configure isolated test environment BEFORE importing backend modules
_TEST_TMP_DIR = tempfile.mkdtemp(prefix="resqmate_p1_02_test_")
_TEST_DB_PATH = os.path.join(_TEST_TMP_DIR, "test_resqmate_p1_02.db")
_VALID_TEST_JWT_SECRET = "p1-02-isolated-test-jwt-secret-key-at-least-32-bytes"
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_PATH}"
os.environ["JWT_SECRET"] = _VALID_TEST_JWT_SECRET

from backend.database import Base, engine  # noqa: E402
from backend.main import app  # noqa: E402
from backend.routes.users import pwd_context  # noqa: E402
from backend.security import (  # noqa: E402
    JWT_ALGORITHM,
    create_access_token,
    get_jwt_secret,
    validate_jwt_config,
)

assert str(engine.url).startswith("sqlite:///") and _TEST_TMP_DIR in str(engine.url), (
    f"Refusing to run tests against non-isolated database: {engine.url}"
)


@pytest.fixture(scope="session", autouse=True)
def cleanup_temp_dir():
    yield
    engine.dispose()
    shutil.rmtree(_TEST_TMP_DIR, ignore_errors=True)


@pytest.fixture(autouse=True)
def reset_database_and_secret(monkeypatch):
    """Restore valid isolated JWT_SECRET and clean schema before every test."""
    monkeypatch.setenv("JWT_SECRET", _VALID_TEST_JWT_SECRET)
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _seed_user(
    *,
    first_name: str,
    last_name: str,
    email: str,
    password_value: str,
    role: str = "community_user",
    hash_password: bool = True,
) -> int:
    stored_password = pwd_context.hash(password_value) if hash_password else password_value
    with engine.begin() as conn:
        res = conn.execute(
            text(
                """
                INSERT INTO users (first_name, last_name, email, password, role, phone_number, dob)
                VALUES (:first_name, :last_name, :email, :password, :role, '09171234567', '1995-01-01')
                """
            ),
            {
                "first_name": first_name,
                "last_name": last_name,
                "email": email,
                "password": stored_password,
                "role": role,
            },
        )
        return res.lastrowid


# =====================================================================
# 1. Missing and Weak JWT Secret Rejection (Startup & Runtime)
# =====================================================================


@pytest.mark.parametrize(
    "bad_secret",
    [
        None,
        "",
        "   \t\n  ",
        "supersecretkey",
        "SUPERSECRETKEY",
        "short-secret-only-31-bytes-1234",
        "   short-secret-padded-26-bytes   ",
        "\t  " + ("x" * 31) + " \n",
    ],
)
def test_missing_or_weak_jwt_secret_rejected_on_validation_and_startup(monkeypatch, bad_secret):
    if bad_secret is None:
        monkeypatch.delenv("JWT_SECRET", raising=False)
    else:
        monkeypatch.setenv("JWT_SECRET", bad_secret)

    with pytest.raises(RuntimeError) as exc_info:
        validate_jwt_config()

    # Error message must never echo back the secret value
    if bad_secret and bad_secret.strip():
        assert bad_secret.strip() not in str(exc_info.value)

    with pytest.raises(RuntimeError):
        get_jwt_secret()

    # FastAPI lifespan startup must fail fast when JWT_SECRET is invalid
    with pytest.raises(RuntimeError):
        with TestClient(app):
            pass


# =====================================================================
# 2. Valid JWT Generation, Verification, Expiry, Signature & Binding
# =====================================================================


def test_valid_jwt_generation_and_verification(client):
    user_id = _seed_user(
        first_name="Alice",
        last_name="User",
        email="alice@example.com",
        password_value="StrongPass123!",
        role="community_user",
    )

    token = create_access_token(user_id=user_id, role="community_user")
    decoded = jwt.decode(token, _VALID_TEST_JWT_SECRET, algorithms=[JWT_ALGORITHM])
    assert decoded["sub"] == str(user_id)
    assert decoded["role"] == "community_user"
    assert "exp" in decoded

    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET session_token = :token WHERE user_id = :uid"),
            {"token": token, "uid": user_id},
        )

    res = client.get("/notifications/", headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 200


def test_invalid_signature_and_expired_token_rejected(client):
    user_id = _seed_user(
        first_name="Alice",
        last_name="User",
        email="alice@example.com",
        password_value="StrongPass123!",
    )

    # Token signed with wrong secret
    wrong_secret_token = jwt.encode(
        {
            "sub": str(user_id),
            "role": "community_user",
            "exp": datetime.now(timezone.utc) + timedelta(hours=1),
        },
        "completely-different-secret-key-at-least-32-bytes",
        algorithm=JWT_ALGORITHM,
    )
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET session_token = :token WHERE user_id = :uid"),
            {"token": wrong_secret_token, "uid": user_id},
        )
    res_wrong = client.get("/notifications/", headers={"Authorization": f"Bearer {wrong_secret_token}"})
    assert res_wrong.status_code == 401

    # Expired token signed with valid secret
    expired_token = create_access_token(
        user_id=user_id,
        role="community_user",
        expires_delta=timedelta(seconds=-10),
    )
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET session_token = :token WHERE user_id = :uid"),
            {"token": expired_token, "uid": user_id},
        )
    res_expired = client.get("/notifications/", headers={"Authorization": f"Bearer {expired_token}"})
    assert res_expired.status_code == 401
    assert "expired" in res_expired.json()["detail"].lower()


def test_jwt_subject_bound_to_database_user(client):
    user_a = _seed_user(
        first_name="Alice",
        last_name="User",
        email="alice@example.com",
        password_value="StrongPass123!",
    )
    user_b = _seed_user(
        first_name="Bob",
        last_name="User",
        email="bob@example.com",
        password_value="StrongPass123!",
    )

    # Token carries sub=user_a, but session_token is attached to user_b's DB row
    token_for_a = create_access_token(user_id=user_a, role="community_user")
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET session_token = :token WHERE user_id = :uid"),
            {"token": token_for_a, "uid": user_b},
        )

    res = client.get("/notifications/", headers={"Authorization": f"Bearer {token_for_a}"})
    assert res.status_code == 401

    # Non-integer sub is rejected cleanly with 401
    bad_sub_token = jwt.encode(
        {
            "sub": "not-an-int",
            "role": "community_user",
            "exp": datetime.now(timezone.utc) + timedelta(hours=1),
        },
        _VALID_TEST_JWT_SECRET,
        algorithm=JWT_ALGORITHM,
    )
    res_bad_sub = client.get("/notifications/", headers={"Authorization": f"Bearer {bad_sub_token}"})
    assert res_bad_sub.status_code == 401


def test_logout_invalidates_session_token(client):
    _seed_user(
        first_name="Alice",
        last_name="User",
        email="alice@example.com",
        password_value="StrongPass123!",
    )
    login_res = client.post("/users/login", json={"email": "alice@example.com", "password": "StrongPass123!"})
    assert login_res.status_code == 200
    token = login_res.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    assert client.get("/notifications/", headers=headers).status_code == 200
    logout_res = client.post("/users/logout", headers=headers)
    assert logout_res.status_code == 200
    assert client.get("/notifications/", headers=headers).status_code == 401


# =====================================================================
# 3. Password Security, Plaintext Fallback Rejection & Stdout Hygiene
# =====================================================================


def test_successful_bcrypt_login_and_invalid_password_rejection(client):
    user_id = _seed_user(
        first_name="Alice",
        last_name="Dela Cruz",
        email="alice@example.com",
        password_value="StrongPass123!",
        role="community_user",
    )

    bad_res = client.post("/users/login", json={"email": "alice@example.com", "password": "WrongPassword!"})
    assert bad_res.status_code == 401
    assert bad_res.json()["detail"]["error"] == "Invalid email or password"
    assert bad_res.json()["detail"]["attempts_remaining"] == 2

    ok_res = client.post("/users/login", json={"email": "alice@example.com", "password": "StrongPass123!"})
    assert ok_res.status_code == 200
    body = ok_res.json()
    assert body["message"] == "Login successful"
    assert body["user_id"] == user_id
    assert body["full_name"] == "Alice Dela Cruz"
    assert body["email"] == "alice@example.com"
    assert body["role"] == "community_user"
    assert isinstance(body["token"], str) and len(body["token"]) > 20

    # Successful login resets failed_login_attempts to 0
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT failed_login_attempts, locked_until FROM users WHERE user_id = :uid"),
            {"uid": user_id},
        ).fetchone()
    assert row.failed_login_attempts == 0
    assert row.locked_until is None


def test_plaintext_and_malformed_password_fallback_rejected(client):
    _seed_user(
        first_name="Legacy",
        last_name="Plaintext",
        email="legacy@example.com",
        password_value="PlaintextSecret123!",
        hash_password=False,
    )
    _seed_user(
        first_name="Corrupt",
        last_name="Hash",
        email="corrupt@example.com",
        password_value="$2b$12$notavalidbcrypthashvalue",
        hash_password=False,
    )

    # Exact matching plaintext must NEVER authenticate
    res_plain = client.post(
        "/users/login",
        json={"email": "legacy@example.com", "password": "PlaintextSecret123!"},
    )
    assert res_plain.status_code == 401

    # Malformed bcrypt hash must fail cleanly with 401 (no 500 or plaintext match)
    res_corrupt = client.post(
        "/users/login",
        json={"email": "corrupt@example.com", "password": "$2b$12$notavalidbcrypthashvalue"},
    )
    assert res_corrupt.status_code == 401


def test_no_password_hashes_or_tokens_printed_to_stdout(client, capsys):
    user_id = _seed_user(
        first_name="Quiet",
        last_name="User",
        email="quiet@example.com",
        password_value="TopSecretPass123!",
    )
    with engine.connect() as conn:
        stored_hash = conn.execute(
            text("SELECT password FROM users WHERE user_id = :uid"),
            {"uid": user_id},
        ).scalar()

    # Clear fixture setup stdout
    capsys.readouterr()

    fail_res = client.post("/users/login", json={"email": "quiet@example.com", "password": "WrongPassword!"})
    assert fail_res.status_code == 401
    ok_res = client.post("/users/login", json={"email": "quiet@example.com", "password": "TopSecretPass123!"})
    assert ok_res.status_code == 200
    token = ok_res.json()["token"]

    captured = capsys.readouterr()
    combined_output = captured.out + captured.err
    assert stored_hash not in combined_output
    assert "TopSecretPass123!" not in combined_output
    assert token not in combined_output
    assert "Stored Password Hash" not in combined_output


def test_unknown_email_authentication_behavior(client):
    res = client.post("/users/login", json={"email": "nobody@example.com", "password": "AnyPassword123!"})
    assert res.status_code == 401
    assert res.json()["detail"] == {"error": "Invalid email or password"}


def test_admin_assisted_password_management_compatibility(client):
    _seed_user(
        first_name="Admin",
        last_name="One",
        email="admin@example.com",
        password_value="AdminPass123!",
        role="admin",
    )
    admin_login = client.post("/users/login", json={"email": "admin@example.com", "password": "AdminPass123!"})
    assert admin_login.status_code == 200
    admin_headers = {"Authorization": f"Bearer {admin_login.json()['token']}"}

    # Admin creates user with bcrypt-hashed password
    create_res = client.post(
        "/users/create",
        json={
            "first_name": "Managed",
            "last_name": "User",
            "email": "managed@example.com",
            "phone_number": "09179998888",
            "password": "InitialUserPass123!",
            "role": "community_user",
        },
        headers=admin_headers,
    )
    assert create_res.status_code == 200
    managed_id = create_res.json()["user_id"]

    with engine.connect() as conn:
        initial_hash = conn.execute(
            text("SELECT password FROM users WHERE user_id = :uid"),
            {"uid": managed_id},
        ).scalar()
    assert initial_hash.startswith(("$2a$", "$2b$", "$2y$"))

    # User logs in with admin-provisioned password
    assert (
        client.post(
            "/users/login",
            json={"email": "managed@example.com", "password": "InitialUserPass123!"},
        ).status_code
        == 200
    )

    # Admin-assisted bcrypt password reset allows login with new password and rejects old password
    new_hash = pwd_context.hash("AdminResetPass456!")
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET password = :pw WHERE user_id = :uid"),
            {"pw": new_hash, "uid": managed_id},
        )

    assert (
        client.post(
            "/users/login",
            json={"email": "managed@example.com", "password": "InitialUserPass123!"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/users/login",
            json={"email": "managed@example.com", "password": "AdminResetPass456!"},
        ).status_code
        == 200
    )


# =====================================================================
# 4. Account Lockout Thresholds, Active Enforcement & Expiration Recovery
# =====================================================================


def test_three_attempt_lockout_threshold_and_active_lockout_enforcement(client):
    _seed_user(
        first_name="Locked",
        last_name="User",
        email="locked@example.com",
        password_value="CorrectPass123!",
    )

    # Attempt 1: 2 remaining
    r1 = client.post("/users/login", json={"email": "locked@example.com", "password": "Wrong1!"})
    assert r1.status_code == 401
    assert r1.json()["detail"]["attempts_remaining"] == 2

    # Attempt 2: 1 remaining
    r2 = client.post("/users/login", json={"email": "locked@example.com", "password": "Wrong2!"})
    assert r2.status_code == 401
    assert r2.json()["detail"]["attempts_remaining"] == 1

    # Attempt 3: locked for 3 minutes (403) with preserved locked_until + retry_after_seconds
    r3 = client.post("/users/login", json={"email": "locked@example.com", "password": "Wrong3!"})
    assert r3.status_code == 403
    d3 = r3.json()["detail"]
    assert d3["attempts_remaining"] == 0
    assert isinstance(d3["locked_until"], str) and "T" in d3["locked_until"]
    assert not d3["locked_until"].endswith("Z")  # preserves existing naive-UTC ISO contract
    assert isinstance(d3["retry_after_seconds"], int) and 1 <= d3["retry_after_seconds"] <= 180

    # Active lockout rejects even the CORRECT password
    r_correct_while_locked = client.post(
        "/users/login",
        json={"email": "locked@example.com", "password": "CorrectPass123!"},
    )
    assert r_correct_while_locked.status_code == 403
    assert r_correct_while_locked.json()["detail"]["attempts_remaining"] == 0
    assert r_correct_while_locked.json()["detail"]["retry_after_seconds"] >= 1


def test_expired_lockout_resets_counter_for_new_failed_attempts(client):
    user_id = _seed_user(
        first_name="Expire",
        last_name="Fail",
        email="expire_fail@example.com",
        password_value="CorrectPass123!",
    )

    # Trigger lockout with 3 failed attempts
    for idx in range(3):
        res = client.post("/users/login", json={"email": "expire_fail@example.com", "password": f"Bad{idx}!"})
        assert res.status_code == (403 if idx == 2 else 401)

    # Simulate lockout expiration in isolated DB
    expired_dt = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(seconds=10)
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET locked_until = :expired WHERE user_id = :uid"),
            {"expired": expired_dt, "uid": user_id},
        )

    # First wrong password after expiration must reset counter -> 2 attempts remaining (NOT immediate 403)
    after_1 = client.post("/users/login", json={"email": "expire_fail@example.com", "password": "StillWrong1!"})
    assert after_1.status_code == 401
    assert after_1.json()["detail"]["attempts_remaining"] == 2

    # Second wrong password -> 1 attempt remaining
    after_2 = client.post("/users/login", json={"email": "expire_fail@example.com", "password": "StillWrong2!"})
    assert after_2.status_code == 401
    assert after_2.json()["detail"]["attempts_remaining"] == 1

    # Third wrong password -> locked again
    after_3 = client.post("/users/login", json={"email": "expire_fail@example.com", "password": "StillWrong3!"})
    assert after_3.status_code == 403
    assert after_3.json()["detail"]["attempts_remaining"] == 0


def test_correct_password_recovers_after_lockout_expiration(client):
    user_id = _seed_user(
        first_name="Expire",
        last_name="Recover",
        email="expire_ok@example.com",
        password_value="CorrectPass123!",
    )

    for idx in range(3):
        client.post("/users/login", json={"email": "expire_ok@example.com", "password": f"Bad{idx}!"})

    expired_dt = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(seconds=10)
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET locked_until = :expired WHERE user_id = :uid"),
            {"expired": expired_dt, "uid": user_id},
        )

    ok_res = client.post("/users/login", json={"email": "expire_ok@example.com", "password": "CorrectPass123!"})
    assert ok_res.status_code == 200
    assert "token" in ok_res.json()

    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT failed_login_attempts, locked_until FROM users WHERE user_id = :uid"),
            {"uid": user_id},
        ).fetchone()
    assert row.failed_login_attempts == 0
    assert row.locked_until is None


def test_jwt_jti_guarantees_unique_tokens_within_same_second():
    token_1 = create_access_token(user_id=42, role="community_user")
    token_2 = create_access_token(user_id=42, role="community_user")

    assert token_1 != token_2

    decoded_1 = jwt.decode(token_1, _VALID_TEST_JWT_SECRET, algorithms=[JWT_ALGORITHM])
    decoded_2 = jwt.decode(token_2, _VALID_TEST_JWT_SECRET, algorithms=[JWT_ALGORITHM])

    assert decoded_1["sub"] == "42" and decoded_2["sub"] == "42"
    assert decoded_1["role"] == "community_user" and decoded_2["role"] == "community_user"
    assert "exp" in decoded_1 and "exp" in decoded_2
    assert isinstance(decoded_1.get("jti"), str) and len(decoded_1["jti"]) >= 32
    assert isinstance(decoded_2.get("jti"), str) and len(decoded_2["jti"]) >= 32
    assert decoded_1["jti"] != decoded_2["jti"]


def test_concurrent_failed_login_attempts_enforce_lockout_without_lost_updates(client):
    """
    Isolated SQLite concurrency check: verifies atomic SQL failure updates do not
    lose updates or exceed the lockout threshold under parallel failed login bursts.
    (Does not substitute for live MySQL 8 InnoDB runtime verification.)
    """
    user_id = _seed_user(
        first_name="Burst",
        last_name="User",
        email="burst@example.com",
        password_value="CorrectPass123!",
    )

    num_threads = 5
    barrier = threading.Barrier(num_threads)

    def attempt_bad_login(idx: int):
        barrier.wait()
        return client.post(
            "/users/login",
            json={"email": "burst@example.com", "password": f"WrongPass{idx}!"},
        )

    with ThreadPoolExecutor(max_workers=num_threads) as pool:
        responses = list(pool.map(attempt_bad_login, range(num_threads)))

    status_codes = [r.status_code for r in responses]
    assert all(code in (401, 403) for code in status_codes), f"Unexpected status codes: {status_codes}"
    assert status_codes.count(401) == 2, f"Expected exactly 2 pre-lockout 401s, got {status_codes}"
    assert status_codes.count(403) == 3, f"Expected 3 lockout 403s, got {status_codes}"

    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT failed_login_attempts, locked_until FROM users WHERE user_id = :uid"),
            {"uid": user_id},
        ).fetchone()
    assert row.failed_login_attempts == 3
    assert row.locked_until is not None


def test_concurrent_valid_and_invalid_logins_at_lockout_threshold(client):
    """
    Isolated SQLite concurrency check at the 3rd-failure threshold:
    simultaneous valid and invalid logins must serialize into one of two
    consistent outcomes—never allowing a valid login to bypass an active lockout
    and never losing the invalid login's state update.
    (Does not substitute for live MySQL 8 InnoDB runtime verification.)
    """
    user_id = _seed_user(
        first_name="Race",
        last_name="User",
        email="race@example.com",
        password_value="CorrectPass123!",
    )

    # Seed 2 prior failed attempts so the next wrong password triggers lockout
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET failed_login_attempts = 2, locked_until = NULL WHERE user_id = :uid"),
            {"uid": user_id},
        )

    barrier = threading.Barrier(2)

    def submit_login(password: str):
        barrier.wait()
        return client.post("/users/login", json={"email": "race@example.com", "password": password})

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_invalid = pool.submit(submit_login, "WrongThirdAttempt!")
        fut_valid = pool.submit(submit_login, "CorrectPass123!")
        res_invalid = fut_invalid.result()
        res_valid = fut_valid.result()

    assert res_invalid.status_code in (401, 403)
    assert res_valid.status_code in (200, 403)

    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT failed_login_attempts, locked_until, session_token FROM users WHERE user_id = :uid"),
            {"uid": user_id},
        ).fetchone()

    if res_invalid.status_code == 403:
        # Invalid request reached 3rd failure first -> valid request MUST NOT bypass active lockout
        assert res_valid.status_code == 403
        assert row.failed_login_attempts == 3
        assert row.locked_until is not None
        assert row.session_token is None
    else:
        # Valid request succeeded before lockout -> reset to 0, then invalid incremented cleanly to 1
        assert res_valid.status_code == 200
        assert res_invalid.status_code == 401
        assert res_invalid.json()["detail"]["attempts_remaining"] == 2
        assert row.failed_login_attempts == 1
        assert row.locked_until is None
        assert row.session_token == res_valid.json()["token"]


# =====================================================================
# 5. Frontend Token Logging & Weak Fallback Static Regression Checks
# =====================================================================


def test_no_frontend_token_logging_or_weak_jwt_fallback():
    repo_root = Path(__file__).resolve().parent.parent

    # Frontend files must not log JWT tokens or stored user objects containing tokens
    frontend_targets = [
        repo_root / "frontend/components/loadmodal.js",
        repo_root / "frontend/js/customer-requests.js",
        repo_root / "frontend/js/login.js",
    ]
    token_log_re = re.compile(
        r"""console\.(?:log|info|debug|warn)\s*\([^)]*(?:token|USER:|TOKEN)""",
        re.IGNORECASE,
    )
    for js_file in frontend_targets:
        content = js_file.read_text(encoding="utf-8")
        assert not token_log_re.search(content), f"Found sensitive token/user console log in {js_file.name}"

    # Backend must not contain hardcoded supersecretkey fallback or password-hash prints
    for py_file in (repo_root / "backend").rglob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        assert 'os.getenv("JWT_SECRET", "supersecretkey")' not in content, (
            f"Weak JWT_SECRET fallback found in {py_file}"
        )
        assert "Stored Password Hash" not in content, (
            f"Password hash print found in {py_file}"
        )
