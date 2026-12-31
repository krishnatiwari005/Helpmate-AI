"""Custom FastAPI authentication, refresh-token rotation, and voice sessions."""

from __future__ import annotations

import hashlib
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Cookie, Depends, Header, HTTPException
from pydantic import BaseModel, EmailStr, Field

from .database import _connect

password_hasher = PasswordHasher()
REFRESH_COOKIE_NAME = "helpmate_refresh"


class RegisterInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    email: EmailStr
    password: str = Field(max_length=128)


class LoginInput(BaseModel):
    email: EmailStr
    password: str = Field(max_length=128)


class UserProfile(BaseModel):
    id: int
    name: str
    email: str
    email_verified: bool = True
    is_active: bool
    created_at: str
    updated_at: str


class AuthResult(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserProfile


class VoiceSessionResult(BaseModel):
    session_token: str
    expires_at: str


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def normalize_email(email: str) -> str:
    return email.strip().lower()


def validate_password(password: str) -> None:
    if len(password) < 10:
        raise HTTPException(400, "Password must be at least 10 characters.")
    if not any(character.isupper() for character in password):
        raise HTTPException(400, "Password must contain an uppercase letter.")
    if not any(character.islower() for character in password):
        raise HTTPException(400, "Password must contain a lowercase letter.")
    if not any(character.isdigit() for character in password):
        raise HTTPException(400, "Password must contain a number.")


def _jwt_secret() -> str:
    secret = os.getenv("HELPMATE_JWT_SECRET", "").strip()
    if not secret:
        raise HTTPException(503, "Authentication is not configured.")
    return secret


def _access_expire_minutes() -> int:
    try:
        value = int(os.getenv("HELPMATE_ACCESS_TOKEN_EXPIRE_MINUTES", "15"))
    except ValueError:
        value = 15
    return max(1, value)


def _refresh_expire_days() -> int:
    try:
        value = int(os.getenv("HELPMATE_REFRESH_TOKEN_EXPIRE_DAYS", "7"))
    except ValueError:
        value = 7
    return max(1, value)


def create_access_token(user_id: int) -> str:
    now = _now()
    expires = now + timedelta(minutes=_access_expire_minutes())
    with _connect() as connection:
        row = connection.execute(
            "SELECT access_session_version FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
    session_version = int(row["access_session_version"]) if row is not None else 0
    return jwt.encode(
        {
            "sub": str(user_id),
            "type": "access",
            "ver": session_version,
            "iat": now,
            "exp": expires,
        },
        _jwt_secret(),
        algorithm="HS256",
    )


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _profile_from_row(row) -> UserProfile:
    return UserProfile(
        id=row["id"],
        name=row["name"],
        email=row["email"],
        email_verified=bool(row["email_verified"]) if "email_verified" in row.keys() else True,
        is_active=bool(row["is_active"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def register_user(payload: RegisterInput) -> tuple[AuthResult, str, datetime]:
    validate_password(payload.password)
    email = normalize_email(payload.email)
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "Name is required.")

    now = _now()
    now_text = _iso(now)
    password_hash = password_hasher.hash(payload.password)
    with _connect() as connection:
        try:
            cursor = connection.execute(
                """
                INSERT INTO users
                    (name, email, password_hash, email_verified,
                     access_session_version, is_active, created_at, updated_at)
                VALUES (?, ?, ?, 0, 0, 1, ?, ?)
                """,
                (name, email, password_hash, now_text, now_text),
            )
            user_id = cursor.lastrowid
        except Exception as exc:
            if "UNIQUE" in str(exc).upper():
                raise HTTPException(409, "An account with this email already exists.") from exc
            raise
        row = connection.execute(
            "SELECT id, name, email, email_verified, access_session_version, "
            "is_active, created_at, updated_at "
            "FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()

    issue_verification_token(row["id"])
    refresh_token, refresh_expires = issue_refresh_token(row["id"])
    return (
        AuthResult(
            access_token=create_access_token(row["id"]),
            user=_profile_from_row(row),
        ),
        refresh_token,
        refresh_expires,
    )


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return password_hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return False


def login_user(payload: LoginInput) -> tuple[AuthResult, str, datetime]:
    email = normalize_email(payload.email)
    with _connect() as connection:
        row = connection.execute(
            "SELECT id, name, email, password_hash, email_verified, "
            "access_session_version, is_active, created_at, updated_at "
            "FROM users WHERE email = ?",
            (email,),
        ).fetchone()
        if row is None or not row["is_active"] or not verify_password(
            row["password_hash"], payload.password
        ):
            raise HTTPException(401, "Invalid email or password.")

    refresh_token, refresh_expires = issue_refresh_token(row["id"])
    return (
        AuthResult(
            access_token=create_access_token(row["id"]),
            user=_profile_from_row(row),
        ),
        refresh_token,
        refresh_expires,
    )


def issue_refresh_token(user_id: int) -> tuple[str, datetime]:
    token = secrets.token_urlsafe(48)
    expires = _now() + timedelta(days=_refresh_expire_days())
    now = _now()
    with _connect() as connection:
        connection.execute(
            """
            INSERT INTO refresh_tokens
                (user_id, token_hash, expires_at, revoked_at, created_at)
            VALUES (?, ?, ?, NULL, ?)
            """,
            (user_id, _token_hash(token), _iso(expires), _iso(now)),
        )
    return token, expires


def rotate_refresh_token(refresh_token: str) -> tuple[AuthResult, str, datetime]:
    token_hash = _token_hash(refresh_token)
    now = _now()
    with _connect() as connection:
        row = connection.execute(
            """
            SELECT rt.id, rt.user_id, rt.expires_at, rt.revoked_at,
                   u.name, u.email, u.email_verified, u.access_session_version,
                   u.is_active, u.created_at, u.updated_at
            FROM refresh_tokens rt
            JOIN users u ON u.id = rt.user_id
            WHERE rt.token_hash = ?
            """,
            (token_hash,),
        ).fetchone()
        if row is None:
            raise HTTPException(401, "Refresh session is invalid.")
        if row["revoked_at"] is not None:
            raise HTTPException(401, "Refresh session is invalid.")
        try:
            expires = datetime.fromisoformat(row["expires_at"])
        except ValueError:
            expires = now - timedelta(seconds=1)
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if not row["is_active"] or expires <= now:
            raise HTTPException(401, "Refresh session is invalid.")

        connection.execute(
            "UPDATE refresh_tokens SET revoked_at = ? WHERE id = ?",
            (_iso(now), row["id"]),
        )
        new_token = secrets.token_urlsafe(48)
        new_expires = now + timedelta(days=_refresh_expire_days())
        connection.execute(
            """
            INSERT INTO refresh_tokens
                (user_id, token_hash, expires_at, revoked_at, created_at)
            VALUES (?, ?, ?, NULL, ?)
            """,
            (
                row["user_id"],
                _token_hash(new_token),
                _iso(new_expires),
                _iso(now),
            ),
        )

    profile_row = {
        "id": row["user_id"],
        "name": row["name"],
        "email": row["email"],
        "email_verified": row["email_verified"],
        "is_active": row["is_active"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    profile = UserProfile(**profile_row)
    return (
        AuthResult(
            access_token=create_access_token(row["user_id"]),
            user=profile,
        ),
        new_token,
        new_expires,
    )


def revoke_refresh_token(refresh_token: str) -> None:
    if not refresh_token:
        return
    with _connect() as connection:
        connection.execute(
            "UPDATE refresh_tokens SET revoked_at = ? "
            "WHERE token_hash = ? AND revoked_at IS NULL",
            (_iso(_now()), _token_hash(refresh_token)),
        )


def revoke_all_refresh_tokens(user_id: int) -> None:
    with _connect() as connection:
        connection.execute(
            "UPDATE refresh_tokens SET revoked_at = ? "
            "WHERE user_id = ? AND revoked_at IS NULL",
            (_iso(_now()), user_id),
        )
        connection.execute(
            "UPDATE users SET access_session_version = access_session_version + 1 "
            "WHERE id = ?",
            (user_id,),
        )


def get_current_user(
    authorization: Annotated[str | None, Header()] = None,
) -> UserProfile:
    if not authorization:
        raise HTTPException(401, "Authentication is required.")
    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.casefold() != "bearer" or not token.strip():
        raise HTTPException(401, "Authentication is required.")

    try:
        payload = jwt.decode(
            token.strip(),
            _jwt_secret(),
            algorithms=["HS256"],
            options={"require": ["sub", "exp", "type", "ver"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(401, "Access token has expired.") from exc
    except jwt.InvalidTokenError as exc:
        raise HTTPException(401, "Invalid access token.") from exc

    if payload.get("type") != "access":
        raise HTTPException(401, "Invalid access token.")
    try:
        token_session_version = int(payload["ver"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(401, "Invalid access token.") from exc
    try:
        user_id = int(payload["sub"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(401, "Invalid access token.") from exc

    with _connect() as connection:
        row = connection.execute(
            "SELECT id, name, email, email_verified, access_session_version, "
            "is_active, created_at, updated_at "
            "FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
    if (
        row is None
        or not row["is_active"]
        or int(row["access_session_version"]) != token_session_version
    ):
        raise HTTPException(401, "Authentication is required.")
    return _profile_from_row(row)


CurrentUser = Annotated[UserProfile, Depends(get_current_user)]


def issue_voice_session(user_id: int) -> VoiceSessionResult:
    token = secrets.token_urlsafe(48)
    now = _now()
    expires = now + timedelta(minutes=30)
    with _connect() as connection:
        connection.execute(
            """
            INSERT INTO voice_sessions
                (user_id, session_token_hash, expires_at, revoked_at, created_at)
            VALUES (?, ?, ?, NULL, ?)
            """,
            (user_id, _token_hash(token), _iso(expires), _iso(now)),
        )
    return VoiceSessionResult(session_token=token, expires_at=_iso(expires))


def verify_voice_session(token: str) -> int:
    if not token:
        raise HTTPException(401, "Valid voice session credentials are required.")
    now = _now()
    with _connect() as connection:
        row = connection.execute(
            """
            SELECT vs.user_id, vs.expires_at, vs.revoked_at, u.is_active
            FROM voice_sessions vs
            JOIN users u ON u.id = vs.user_id
            WHERE vs.session_token_hash = ?
            """,
            (_token_hash(token),),
        ).fetchone()
    if row is None or row["revoked_at"] is not None or not row["is_active"]:
        raise HTTPException(401, "Valid voice session credentials are required.")
    try:
        expires = datetime.fromisoformat(row["expires_at"])
    except ValueError:
        expires = now - timedelta(seconds=1)
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires <= now:
        raise HTTPException(401, "Voice session credentials have expired.")
    return int(row["user_id"])


class VoiceSessionBindInput(BaseModel):
    session_token: str
    runner_token: str


class VoiceSessionRevokeInput(BaseModel):
    session_token: str


class RecoveryRequestInput(BaseModel):
    email: EmailStr


class RecoveryConfirmInput(BaseModel):
    token: str
    new_password: str = Field(max_length=128)


class VerificationRequestInput(BaseModel):
    email: EmailStr


class VerificationConfirmInput(BaseModel):
    token: str


def bind_voice_runner_token(user_id: int, session_token: str, runner_token: str) -> None:
    if not runner_token.strip():
        raise HTTPException(400, "A runner session token is required.")
    token_hash = _token_hash(session_token)
    runner_hash = _token_hash(runner_token)
    with _connect() as connection:
        row = connection.execute(
            "SELECT id FROM voice_sessions "
            "WHERE session_token_hash = ? AND user_id = ? "
            "AND revoked_at IS NULL",
            (token_hash, user_id),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Voice session not found.")
        connection.execute(
            "UPDATE voice_sessions SET runner_token_hash = ? WHERE id = ?",
            (runner_hash, row["id"]),
        )


def revoke_voice_session(user_id: int, session_token: str) -> None:
    if not session_token.strip():
        raise HTTPException(400, "A voice session token is required.")
    with _connect() as connection:
        cursor = connection.execute(
            "UPDATE voice_sessions SET revoked_at = ? "
            "WHERE session_token_hash = ? AND user_id = ? AND revoked_at IS NULL",
            (_iso(_now()), _token_hash(session_token), user_id),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Voice session not found.")


def verify_voice_runner_token(runner_token: str) -> int:
    if not runner_token.strip():
        raise HTTPException(401, "Valid voice session credentials are required.")
    now = _now()
    with _connect() as connection:
        row = connection.execute(
            """
            SELECT vs.user_id, vs.expires_at, vs.revoked_at, u.is_active
            FROM voice_sessions vs
            JOIN users u ON u.id = vs.user_id
            WHERE vs.runner_token_hash = ?
            """,
            (_token_hash(runner_token),),
        ).fetchone()
    if row is None or row["revoked_at"] is not None or not row["is_active"]:
        raise HTTPException(401, "Valid voice session credentials are required.")
    try:
        expires = datetime.fromisoformat(row["expires_at"])
    except ValueError:
        expires = now - timedelta(seconds=1)
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires <= now:
        raise HTTPException(401, "Voice session credentials have expired.")
    return int(row["user_id"])


def issue_verification_token(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = _now()
    expires = now + timedelta(hours=24)
    with _connect() as connection:
        connection.execute(
            "DELETE FROM email_verification_tokens WHERE user_id = ? AND used_at IS NULL",
            (user_id,),
        )
        connection.execute(
            """
            INSERT INTO email_verification_tokens
                (user_id, token_hash, expires_at, used_at, created_at)
            VALUES (?, ?, ?, NULL, ?)
            """,
            (user_id, _token_hash(token), _iso(expires), _iso(now)),
        )
    return token


def confirm_verification_token(token: str) -> None:
    now = _now()
    with _connect() as connection:
        row = connection.execute(
            "SELECT id, user_id, expires_at, used_at "
            "FROM email_verification_tokens WHERE token_hash = ?",
            (_token_hash(token),),
        ).fetchone()
        if row is None or row["used_at"] is not None:
            raise HTTPException(400, "Verification token is invalid or already used.")
        expires = datetime.fromisoformat(row["expires_at"])
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires <= now:
            raise HTTPException(400, "Verification token has expired.")
        connection.execute(
            "UPDATE email_verification_tokens SET used_at = ? WHERE id = ?",
            (_iso(now), row["id"]),
        )
        connection.execute(
            "UPDATE users SET email_verified = 1, updated_at = ? WHERE id = ?",
            (_iso(now), row["user_id"]),
        )


def issue_recovery_token(email: str) -> str | None:
    with _connect() as connection:
        row = connection.execute(
            "SELECT id FROM users WHERE email = ?",
            (normalize_email(email),),
        ).fetchone()
        if row is None:
            return None
        token = secrets.token_urlsafe(32)
        now = _now()
        expires = now + timedelta(minutes=30)
        connection.execute(
            "DELETE FROM account_recovery_tokens WHERE user_id = ? AND used_at IS NULL",
            (row["id"],),
        )
        connection.execute(
            """
            INSERT INTO account_recovery_tokens
                (user_id, token_hash, expires_at, used_at, created_at)
            VALUES (?, ?, ?, NULL, ?)
            """,
            (row["id"], _token_hash(token), _iso(expires), _iso(now)),
        )
        return token


def confirm_recovery_token(token: str, new_password: str) -> None:
    validate_password(new_password)
    now = _now()
    with _connect() as connection:
        row = connection.execute(
            "SELECT id, user_id, expires_at, used_at "
            "FROM account_recovery_tokens WHERE token_hash = ?",
            (_token_hash(token),),
        ).fetchone()
        if row is None or row["used_at"] is not None:
            raise HTTPException(400, "Recovery token is invalid or already used.")
        expires = datetime.fromisoformat(row["expires_at"])
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires <= now:
            raise HTTPException(400, "Recovery token has expired.")
        password_hash = password_hasher.hash(new_password)
        connection.execute(
            "UPDATE account_recovery_tokens SET used_at = ? WHERE id = ?",
            (_iso(now), row["id"]),
        )
        connection.execute(
            "UPDATE users SET password_hash = ?, access_session_version = "
            "access_session_version + 1, updated_at = ? WHERE id = ?",
            (password_hash, _iso(now), row["user_id"]),
        )
        connection.execute(
            "UPDATE refresh_tokens SET revoked_at = ? "
            "WHERE user_id = ? AND revoked_at IS NULL",
            (_iso(now), row["user_id"]),
        )
