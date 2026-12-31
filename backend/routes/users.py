import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Optional
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from passlib.context import CryptContext

from backend.audit import log_audit
from backend.database import engine
from backend.security import get_current_user, get_current_admin, create_access_token

logger = logging.getLogger(__name__)
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

MAX_FAILED_LOGIN_ATTEMPTS = 3
LOCKOUT_DURATION_MINUTES = 3
MIN_PASSWORD_LENGTH = 8
_DUMMY_PASSWORD_HASH = pwd_context.hash("resqmate-dummy-timing-guard")
_BCRYPT_PREFIXES = ("$2a$", "$2b$", "$2y$")
_SUPPORTED_ROLE_MAP = {
    "community_user": "community_user",
    "community": "community_user",
    "staff": "staff",
    "admin": "admin",
}

router = APIRouter()


def _resolve_supported_role(raw_role: Optional[str]) -> str:
    """Validate and normalize a role value against the supported role mapping."""
    normalized = (raw_role or "").strip().lower()
    if normalized not in _SUPPORTED_ROLE_MAP:
        raise HTTPException(
            status_code=400,
            detail="Unsupported role. Allowed values: community_user, staff, admin.",
        )
    return _SUPPORTED_ROLE_MAP[normalized]


def _validate_new_password(password: str) -> None:
    """Require at least MIN_PASSWORD_LENGTH non-whitespace characters without altering the password."""
    non_whitespace_count = sum(1 for ch in password if not ch.isspace())
    if non_whitespace_count < MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Password must contain at least {MIN_PASSWORD_LENGTH} non-whitespace characters.",
        )


def _utc_now_naive() -> datetime:
    """Return current UTC time as naive datetime truncated to whole seconds for MySQL/SQLite consistency."""
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _parse_utc_naive(value) -> Optional[datetime]:
    """Normalize a DB datetime (datetime object on MySQL or ISO/space string on SQLite) to naive UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
    else:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _verify_bcrypt_password(plain_password: str, stored_hash: Optional[str]) -> bool:
    """Verify password strictly against a bcrypt hash; never fall back to plaintext comparison."""
    if not stored_hash or not isinstance(stored_hash, str):
        return False
    if not stored_hash.startswith(_BCRYPT_PREFIXES):
        return False
    try:
        return bool(pwd_context.verify(plain_password, stored_hash))
    except (ValueError, TypeError):
        return False


def _lockout_detail(error_message: str, locked_until: datetime, now: datetime) -> dict:
    retry_after = max(1, int(math.ceil((locked_until - now).total_seconds())))
    return {
        "error": error_message,
        "attempts_remaining": 0,
        "locked_until": locked_until.isoformat(),
        "retry_after_seconds": retry_after,
    }


# =========================
# CHECK EMAIL
# =========================

@router.get("/check-email")
def check_email(email: str):
    with engine.connect() as conn:
        existing = conn.execute(
            text("SELECT user_id FROM users WHERE email = :email"),
            {"email": email}
        ).fetchone()
        
    if existing:
        return {"exists": True}
    return {"exists": False}


# =========================
# CHECK PHONE
# =========================

@router.get("/check-phone")
def check_phone(phone_number: str):
    with engine.connect() as conn:
        existing = conn.execute(
            text("SELECT user_id FROM users WHERE phone_number = :phone_number AND phone_number != ''"),
            {"phone_number": phone_number}
        ).fetchone()
        
    if existing:
        return {"exists": True}
    return {"exists": False}



# =========================
# REQUEST MODELS
# =========================

class RegisterRequest(BaseModel):
    first_name:   str
    last_name:    str
    email:        str
    password:     str
    phone_number: str = ""
    emergency_contact_name: str = ""
    emergency_contact_number: str = ""
    dob:          str = "2000-01-01"
    role:         Optional[str] = "community_user"  # ignored on public signup; kept optional for client compatibility


class LoginRequest(BaseModel):
    email:    str
    password: str


class UpdateUserRequest(BaseModel):
    first_name: str
    last_name: str
    email: str
    phone_number: str = ""
    emergency_contact_name: str = ""
    emergency_contact_number: str = ""
    role: Optional[str] = None
    password: Optional[str] = None


class CreateUserRequest(BaseModel):
    first_name: str
    last_name: str
    email:     str
    phone_number: str = ""
    emergency_contact_name: str = ""
    emergency_contact_number: str = ""
    password:  str
    role:      str = "community_user"


# =========================
# GET ALL USERS
# =========================

@router.get("/")
def get_users(admin: dict = Depends(get_current_admin)):

    with engine.connect() as conn:

        result = conn.execute(
            text("""
                SELECT
                    user_id,
                    CONCAT_WS(' ', first_name, last_name) AS full_name,
                    email,
                    phone_number,
                    emergency_contact_name,
                    emergency_contact_number,
                    dob,
                    role
                FROM users
                ORDER BY user_id ASC
            """)
        )

        users = []
        for row in result:
            users.append({
                "user_id":   row.user_id,
                "full_name": row.full_name,
                "email":     row.email,
                "phone_number": row.phone_number,
                "emergency_contact_name": row.emergency_contact_name,
                "emergency_contact_number": row.emergency_contact_number,
                "dob": row.dob.isoformat() if row.dob else None,
                "role":      row.role
            })

    return users


# =========================
# REGISTER USER (public signup)
# =========================

@router.post("/register")
def register_user(data: RegisterRequest):

    # Public registration must always create a community_user account; never trust client-supplied roles
    db_role = "community_user"

    if " " in data.email:
        raise HTTPException(status_code=400, detail="Email address must not contain spaces.")

    if data.phone_number:
        if not data.phone_number.isdigit() or len(data.phone_number) != 11 or not data.phone_number.startswith("09"):
            raise HTTPException(status_code=400, detail="Phone number must be exactly 11 digits, start with 09, and contain no letters or spaces.")

    if data.emergency_contact_number:
        if not data.emergency_contact_number.isdigit() or len(data.emergency_contact_number) != 11 or not data.emergency_contact_number.startswith("09"):
            raise HTTPException(status_code=400, detail="Emergency contact number must be exactly 11 digits, start with 09, and contain no letters or spaces.")

    with engine.begin() as conn:

        existing = conn.execute(
            text("SELECT user_id FROM users WHERE email = :email"),
            {"email": data.email}
        ).fetchone()

        if existing:
            raise HTTPException(status_code=400, detail="Email already registered")

        if data.phone_number:
            existing_phone = conn.execute(
                text("SELECT user_id FROM users WHERE phone_number = :phone_number AND phone_number != ''"),
                {"phone_number": data.phone_number}
            ).fetchone()

            if existing_phone:
                raise HTTPException(status_code=400, detail="Phone number already registered")

        result = conn.execute(
            text("""
                INSERT INTO users
                    (first_name, last_name, email, password, role, phone_number, emergency_contact_name, emergency_contact_number, dob)
                VALUES
                    (:first_name, :last_name, :email, :password, :role, :phone_number, :emergency_contact_name, :emergency_contact_number, :dob)
            """),
            {
                "first_name":   data.first_name,
                "last_name":    data.last_name,
                "email":        data.email,
                "password":     pwd_context.hash(data.password),
                "role":         db_role,
                "phone_number": data.phone_number,
                "emergency_contact_name": data.emergency_contact_name,
                "emergency_contact_number": data.emergency_contact_number,
                "dob":          data.dob
            }
        )

        user_id = result.lastrowid

    return {
        "message":    "User registered successfully",
        "user_id":    user_id,
        "first_name": data.first_name,
        "last_name":  data.last_name,
        "full_name":  f"{data.first_name} {data.last_name}",
        "email":      data.email,
        "role":       db_role
    }


# =========================
# CREATE USER (admin panel)
# =========================

@router.post("/create")
def create_user(data: CreateUserRequest, admin: dict = Depends(get_current_admin)):

    if " " in data.email:
        raise HTTPException(status_code=400, detail="Email address must not contain spaces.")

    _validate_new_password(data.password)
    db_role = _resolve_supported_role(data.role)

    if data.phone_number:
        if not data.phone_number.isdigit() or len(data.phone_number) != 11 or not data.phone_number.startswith("09"):
            raise HTTPException(status_code=400, detail="Phone number must be exactly 11 digits, start with 09, and contain no letters or spaces.")

    if data.emergency_contact_number:
        if not data.emergency_contact_number.isdigit() or len(data.emergency_contact_number) != 11 or not data.emergency_contact_number.startswith("09"):
            raise HTTPException(status_code=400, detail="Emergency contact number must be exactly 11 digits, start with 09, and contain no letters or spaces.")

    with engine.begin() as conn:

        existing = conn.execute(
            text("SELECT user_id FROM users WHERE email = :email"),
            {"email": data.email}
        ).fetchone()

        if existing:
            raise HTTPException(status_code=400, detail="Email already registered")

        if data.phone_number:
            existing_phone = conn.execute(
                text("SELECT user_id FROM users WHERE phone_number = :phone_number AND phone_number != ''"),
                {"phone_number": data.phone_number}
            ).fetchone()

            if existing_phone:
                raise HTTPException(status_code=400, detail="Phone number already registered")

        result = conn.execute(
            text("""
                INSERT INTO users
                    (first_name, last_name, email, password, role, phone_number, emergency_contact_name, emergency_contact_number, dob)
                VALUES
                    (:first_name, :last_name, :email, :password, :role, :phone_number, :emergency_contact_name, :emergency_contact_number, '2000-01-01')
            """),
            {
                "first_name": data.first_name,
                "last_name":  data.last_name,
                "email":      data.email,
                "password":   pwd_context.hash(data.password),
                "role":       db_role,
                "phone_number": data.phone_number,
                "emergency_contact_name": data.emergency_contact_name,
                "emergency_contact_number": data.emergency_contact_number
            }
        )

        user_id = result.lastrowid

    log_audit(admin, f"Admin created user account #{user_id} ({data.email})")

    return {
        "message":  "User created successfully",
        "user_id":  user_id,
        "full_name": f"{data.first_name} {data.last_name}",
        "email":    data.email,
        "phone_number": data.phone_number,
        "role":     db_role
    }


# =========================
# LOGIN USER
# =========================

@router.post("/login")
def login_user(data: LoginRequest):
    if " " in data.email:
        raise HTTPException(
            status_code=400,
            detail={"error": "Email address must not contain spaces."}
        )

    with engine.connect() as conn:
        result = conn.execute(
            text("""
                SELECT
                    user_id,
                    CONCAT_WS(' ', first_name, last_name) AS full_name,
                    email,
                    password,
                    role,
                    failed_login_attempts,
                    locked_until
                FROM users
                WHERE email = :email
            """),
            {"email": data.email}
        ).fetchone()

    if not result:
        # Constant-work dummy bcrypt verification reduces timing differences vs existing emails
        _verify_bcrypt_password(data.password, _DUMMY_PASSWORD_HASH)
        raise HTTPException(
            status_code=401,
            detail={"error": "Invalid email or password"}
        )

    # Check active lockout before verifying password
    now = _utc_now_naive()
    locked_until_dt = _parse_utc_naive(result.locked_until)
    if locked_until_dt and locked_until_dt > now:
        raise HTTPException(
            status_code=403,
            detail=_lockout_detail(
                "Account locked due to too many failed attempts.",
                locked_until_dt,
                now,
            ),
        )

    is_valid = _verify_bcrypt_password(data.password, result.password)

    if not is_valid:
        with engine.begin() as conn:
            now = _utc_now_naive()
            lockout_time = now + timedelta(minutes=LOCKOUT_DURATION_MINUTES)

            # Serialize concurrent lockout updates on row-locking databases (e.g. MySQL InnoDB)
            if conn.dialect.name != "sqlite":
                conn.execute(
                    text("SELECT user_id FROM users WHERE user_id = :uid FOR UPDATE"),
                    {"uid": result.user_id},
                ).fetchone()

            # 1. Atomically reset counter if a previous lockout has expired
            conn.execute(
                text("""
                    UPDATE users
                    SET failed_login_attempts = 0, locked_until = NULL
                    WHERE user_id = :uid
                      AND locked_until IS NOT NULL
                      AND locked_until <= :now
                """),
                {"uid": result.user_id, "now": now},
            )

            # 2. Atomically increment failed attempts only while account is not actively locked
            conn.execute(
                text("""
                    UPDATE users
                    SET failed_login_attempts = COALESCE(failed_login_attempts, 0) + 1
                    WHERE user_id = :uid
                      AND (locked_until IS NULL OR locked_until <= :now)
                """),
                {"uid": result.user_id, "now": now},
            )

            # 3. Atomically set lockout timestamp once threshold is reached
            conn.execute(
                text("""
                    UPDATE users
                    SET locked_until = :lock_time
                    WHERE user_id = :uid
                      AND failed_login_attempts >= :max_attempts
                      AND (locked_until IS NULL OR locked_until <= :now)
                """),
                {
                    "uid": result.user_id,
                    "lock_time": lockout_time,
                    "max_attempts": MAX_FAILED_LOGIN_ATTEMPTS,
                    "now": now,
                },
            )

            state = conn.execute(
                text("SELECT failed_login_attempts, locked_until FROM users WHERE user_id = :uid"),
                {"uid": result.user_id},
            ).fetchone()

        updated_locked_until = _parse_utc_naive(state.locked_until) if state else None
        updated_attempts = (state.failed_login_attempts or 0) if state else MAX_FAILED_LOGIN_ATTEMPTS

        if updated_locked_until and updated_locked_until > now:
            raise HTTPException(
                status_code=403,
                detail=_lockout_detail(
                    "Too many failed attempts. Account locked for 3 minutes.",
                    updated_locked_until,
                    now,
                ),
            )

        attempts_remaining = max(0, MAX_FAILED_LOGIN_ATTEMPTS - updated_attempts)
        raise HTTPException(
            status_code=401,
            detail={"error": "Invalid email or password", "attempts_remaining": attempts_remaining},
        )

    # Generate JWT session token via centralized security module
    session_token = create_access_token(user_id=result.user_id, role=result.role)

    with engine.begin() as conn:
        now = _utc_now_naive()
        if conn.dialect.name != "sqlite":
            conn.execute(
                text("SELECT user_id FROM users WHERE user_id = :uid FOR UPDATE"),
                {"uid": result.user_id},
            ).fetchone()

        update_res = conn.execute(
            text("""
                UPDATE users
                SET session_token = :token, failed_login_attempts = 0, locked_until = NULL
                WHERE user_id = :uid
                  AND (locked_until IS NULL OR locked_until <= :now)
            """),
            {"token": session_token, "uid": result.user_id, "now": now},
        )

        if update_res.rowcount == 0:
            lock_row = conn.execute(
                text("SELECT locked_until FROM users WHERE user_id = :uid"),
                {"uid": result.user_id},
            ).fetchone()
            active_lock = _parse_utc_naive(lock_row.locked_until) if lock_row else None
            if active_lock and active_lock > now:
                raise HTTPException(
                    status_code=403,
                    detail=_lockout_detail(
                        "Account locked due to too many failed attempts.",
                        active_lock,
                        now,
                    ),
                )
            raise HTTPException(status_code=401, detail={"error": "Invalid email or password"})

    return {
        "message":  "Login successful",
        "user_id":  result.user_id,
        "full_name": result.full_name,
        "email":    result.email,
        "role":     result.role,
        "token":    session_token
    }

# =========================
# LOGOUT USER
# =========================

@router.post("/logout")
def logout_user(user: dict = Depends(get_current_user)):
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET session_token = NULL WHERE user_id = :uid"),
            {"uid": user["user_id"]}
        )
    return {"message": "Logged out successfully"}


# =========================
# UPDATE USER
# =========================
@router.put("/{user_id}")
def update_user(
    user_id: int,
    data: UpdateUserRequest,
    admin: dict = Depends(get_current_admin)
):

    if " " in data.email:
        raise HTTPException(status_code=400, detail="Email address must not contain spaces.")

    if data.phone_number:
        if not data.phone_number.isdigit() or len(data.phone_number) != 11 or not data.phone_number.startswith("09"):
            raise HTTPException(status_code=400, detail="Phone number must be exactly 11 digits, start with 09, and contain no letters or spaces.")

    if data.emergency_contact_number:
        if not data.emergency_contact_number.isdigit() or len(data.emergency_contact_number) != 11 or not data.emergency_contact_number.startswith("09"):
            raise HTTPException(status_code=400, detail="Emergency contact number must be exactly 11 digits, start with 09, and contain no letters or spaces.")

    password_changed = False
    new_password_hash = None
    if data.password is not None and data.password != "":
        _validate_new_password(data.password)
        password_changed = True
        new_password_hash = pwd_context.hash(data.password)

    with engine.begin() as conn:

        # 1. Fetch existing user
        target_user = conn.execute(
            text("SELECT email, role FROM users WHERE user_id = :uid"),
            {"uid": user_id}
        ).fetchone()

        if not target_user:
            raise HTTPException(status_code=404, detail="User not found")

        # 2. Determine db_role
        if data.role is None or data.role.strip() == "":
            db_role = target_user.role
        else:
            db_role = _resolve_supported_role(data.role)

        if user_id == admin["user_id"] and db_role != "admin":
            raise HTTPException(status_code=400, detail="Cannot remove your own admin role.")

        # 3. Check email uniqueness
        existing_email = conn.execute(
            text("SELECT user_id FROM users WHERE email = :email AND user_id != :uid"),
            {"email": data.email, "uid": user_id}
        ).fetchone()

        if existing_email:
            raise HTTPException(status_code=400, detail="Email already registered")

        # 4. Check phone uniqueness
        if data.phone_number:
            existing_phone = conn.execute(
                text("SELECT user_id FROM users WHERE phone_number = :phone_number AND phone_number != '' AND user_id != :uid"),
                {"phone_number": data.phone_number, "uid": user_id}
            ).fetchone()

            if existing_phone:
                raise HTTPException(status_code=400, detail="Phone number already registered")

        # 5. Execute Update
        if password_changed:
            # Invalidate active sessions and clear lockout state on admin-assisted password reset
            conn.execute(
                text("""
                    UPDATE users
                    SET
                        first_name = :first_name,
                        last_name = :last_name,
                        email = :email,
                        role = :role,
                        phone_number = :phone_number,
                        emergency_contact_name = :emergency_contact_name,
                        emergency_contact_number = :emergency_contact_number,
                        password = :password,
                        session_token = NULL,
                        failed_login_attempts = 0,
                        locked_until = NULL
                    WHERE user_id = :user_id
                """),
                {
                    "user_id": user_id,
                    "first_name": data.first_name,
                    "last_name": data.last_name,
                    "email": data.email,
                    "role": db_role,
                    "phone_number": data.phone_number,
                    "emergency_contact_name": data.emergency_contact_name,
                    "emergency_contact_number": data.emergency_contact_number,
                    "password": new_password_hash
                }
            )
        else:
            conn.execute(
                text("""
                    UPDATE users
                    SET
                        first_name = :first_name,
                        last_name = :last_name,
                        email = :email,
                        phone_number = :phone_number,
                        emergency_contact_name = :emergency_contact_name,
                        emergency_contact_number = :emergency_contact_number,
                        role = :role
                    WHERE user_id = :user_id
                """),
                {
                    "user_id": user_id,
                    "first_name": data.first_name,
                    "last_name": data.last_name,
                    "email": data.email,
                    "phone_number": data.phone_number,
                    "emergency_contact_name": data.emergency_contact_name,
                    "emergency_contact_number": data.emergency_contact_number,
                    "role": db_role
                }
            )

    if password_changed:
        log_audit(admin, f"Admin updated user account #{user_id} ({data.email}) and reset password")
    else:
        log_audit(admin, f"Admin updated user account #{user_id} ({data.email})")

    return {
        "message": "User updated successfully"
    }

# =========================
# DELETE USER
# =========================
@router.delete("/{user_id}")
def delete_user(user_id: int, admin: dict = Depends(get_current_admin)):
    if user_id == admin["user_id"]:
        raise HTTPException(status_code=400, detail="Cannot delete your own account.")

    try:
        with engine.begin() as conn:
            # Fetch user details before deletion
            target = conn.execute(
                text("SELECT email FROM users WHERE user_id = :uid"),
                {"uid": user_id}
            ).fetchone()

            if not target:
                raise HTTPException(status_code=404, detail="User not found")

            conn.execute(
                text("DELETE FROM users WHERE user_id = :uid"),
                {"uid": user_id}
            )

        # Log audit outside the transaction to avoid lock/commit issues
        log_audit(admin, f"Admin deleted user account #{user_id} ({target.email})")
        return {"message": "User deleted successfully"}
    except HTTPException:
        raise
    except IntegrityError:
        logger.warning("Cannot delete user_id=%s due to related database records", user_id)
        raise HTTPException(
            status_code=409,
            detail="Cannot delete user because related records exist."
        )
    except Exception:
        logger.exception("Unexpected error deleting user_id=%s", user_id)
        raise HTTPException(status_code=500, detail="Failed to delete user.")
