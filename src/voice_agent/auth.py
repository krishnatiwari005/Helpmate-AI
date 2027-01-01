"""Custom FastAPI authentication, PostgreSQL refresh sessions, and voice sessions."""

from __future__ import annotations

import hashlib
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, Header, HTTPException
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .database import get_db
from .db_models import (
    AccountRecoveryToken,
    RefreshToken,
    User,
    VoiceSession,
)

password_hasher = PasswordHasher()
REFRESH_COOKIE_NAME = "helpmate_refresh"


class RegisterInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    email: EmailStr
    password: str = Field(max_length=128)
    timezone_name: str | None = Field(default=None, max_length=64)

    @field_validator("timezone_name")
    @classmethod
    def _validate_timezone(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("timezone_name must be a valid IANA timezone.") from None
        return value



class LoginInput(BaseModel):
    email: EmailStr
    password: str = Field(max_length=128)


class UserProfile(BaseModel):
    id: int
    name: str
    email: str
    is_active: bool
    timezone_name: str | None
    created_at: str
    updated_at: str


class AuthResult(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserProfile


class VoiceSessionResult(BaseModel):
    session_token: str
    expires_at: str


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


class UserTimezoneInput(BaseModel):
    timezone_name: str = Field(min_length=1, max_length=64)

    @field_validator("timezone_name")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("timezone_name must be a valid IANA timezone.") from None
        return value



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
        return max(1, int(os.getenv("HELPMATE_ACCESS_TOKEN_EXPIRE_MINUTES", "15")))
    except ValueError:
        return 15


def _refresh_expire_days() -> int:
    try:
        return max(1, int(os.getenv("HELPMATE_REFRESH_TOKEN_EXPIRE_DAYS", "7")))
    except ValueError:
        return 7


def _configured_positive_int(name: str, default: int, *, maximum: int) -> int:
    try:
        return max(1, min(maximum, int(os.getenv(name, str(default)))))
    except ValueError:
        return default


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _profile(user: User) -> UserProfile:
    return UserProfile(
        id=user.id,
        name=user.name,
        email=user.email,
        is_active=user.is_active,
        timezone_name=user.timezone_name,
        created_at=user.created_at.isoformat(timespec="seconds"),
        updated_at=user.updated_at.isoformat(timespec="seconds"),
    )


def create_access_token(db: Session, user_id: int) -> str:
    now = _now()
    user = db.get(User, user_id)
    session_version = user.access_session_version if user is not None else 0
    return jwt.encode(
        {
            "sub": str(user_id),
            "type": "access",
            "ver": session_version,
            "iat": now,
            "exp": now + timedelta(minutes=_access_expire_minutes()),
        },
        _jwt_secret(),
        algorithm="HS256",
    )


def register_user(db: Session, payload: RegisterInput) -> UserProfile:
    validate_password(payload.password)
    email = normalize_email(payload.email)
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "Name is required.")
    now = _now()
    user = User(
        name=name,
        email=email,
        password_hash=password_hasher.hash(payload.password),
        # Keep the legacy column for schema compatibility. Authentication no
        # longer depends on this value.
        email_verified=False,
        access_session_version=0,
        is_active=True,
        timezone_name=payload.timezone_name,
        created_at=now,
        updated_at=now,
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "An account with this email already exists.") from exc
    db.commit()
    db.refresh(user)
    return _profile(user)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return password_hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return False


def login_user(db: Session, payload: LoginInput) -> tuple[AuthResult, str, datetime]:
    email = normalize_email(payload.email)
    user = db.scalar(select(User).where(User.email == email))
    if user is None or not user.is_active or not verify_password(user.password_hash, payload.password):
        raise HTTPException(401, "Invalid email or password.")
    refresh_token, refresh_expires = issue_refresh_token(db, user.id)
    db.commit()
    return (
        AuthResult(access_token=create_access_token(db, user.id), user=_profile(user)),
        refresh_token,
        refresh_expires,
    )


def issue_refresh_token(db: Session, user_id: int) -> tuple[str, datetime]:
    token = secrets.token_urlsafe(48)
    now = _now()
    expires = now + timedelta(days=_refresh_expire_days())
    db.add(
        RefreshToken(
            user_id=user_id,
            token_hash=_token_hash(token),
            expires_at=expires,
            revoked_at=None,
            created_at=now,
        )
    )
    db.flush()
    return token, expires


def rotate_refresh_token(
    db: Session,
    refresh_token: str,
) -> tuple[AuthResult, str, datetime]:
    now = _now()
    token_hash = _token_hash(refresh_token)
    try:
        row = db.scalar(
            select(RefreshToken)
            .where(RefreshToken.token_hash == token_hash)
            .with_for_update()
        )
        if row is None or row.revoked_at is not None or row.expires_at <= now:
            raise HTTPException(401, "Refresh session is invalid.")
        user = db.get(User, row.user_id)
        if user is None or not user.is_active:
            raise HTTPException(401, "Refresh session is invalid.")

        row.revoked_at = now
        new_token = secrets.token_urlsafe(48)
        new_expires = now + timedelta(days=_refresh_expire_days())
        db.add(
            RefreshToken(
                user_id=user.id,
                token_hash=_token_hash(new_token),
                expires_at=new_expires,
                revoked_at=None,
                created_at=now,
            )
        )
        db.flush()
        result = AuthResult(
            access_token=create_access_token(db, user.id), user=_profile(user)
        )
        db.commit()
        return result, new_token, new_expires
    except Exception:
        db.rollback()
        raise


def revoke_refresh_token(db: Session, refresh_token: str) -> None:
    if not refresh_token:
        return
    row = db.scalar(
        select(RefreshToken).where(RefreshToken.token_hash == _token_hash(refresh_token))
    )
    if row is not None and row.revoked_at is None:
        row.revoked_at = _now()
        db.commit()


def revoke_all_refresh_tokens(db: Session, user_id: int) -> None:
    now = _now()
    rows = db.scalars(
        select(RefreshToken).where(
            RefreshToken.user_id == user_id,
            RefreshToken.revoked_at.is_(None),
        )
    ).all()
    for row in rows:
        row.revoked_at = now
    user = db.get(User, user_id)
    if user is not None:
        user.access_session_version += 1
    db.commit()


def get_current_user(
    db: Session = Depends(get_db),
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
        user_id = int(payload["sub"])
        token_session_version = int(payload["ver"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(401, "Invalid access token.") from exc
    user = db.get(User, user_id)
    if (
        user is None
        or not user.is_active
        or user.access_session_version != token_session_version
    ):
        raise HTTPException(401, "Authentication is required.")
    return _profile(user)


CurrentUser = Annotated[UserProfile, Depends(get_current_user)]


def issue_voice_session(db: Session, user_id: int) -> VoiceSessionResult:
    token = secrets.token_urlsafe(48)
    now = _now()
    expires = now + timedelta(minutes=30)
    db.add(
        VoiceSession(
            user_id=user_id,
            session_token_hash=_token_hash(token),
            runner_token_hash=None,
            expires_at=expires,
            revoked_at=None,
            created_at=now,
        )
    )
    db.commit()
    return VoiceSessionResult(session_token=token, expires_at=_iso(expires))


def update_user_timezone(db: Session, user_id: int, timezone_name: str) -> UserProfile:
    try:
        ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise HTTPException(400, "A valid IANA timezone is required.") from exc
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        raise HTTPException(401, "Authentication is required.")
    user.timezone_name = timezone_name
    user.updated_at = _now()
    db.commit()
    db.refresh(user)
    return _profile(user)


def verify_voice_session(db: Session, token: str) -> int:
    if not token:
        raise HTTPException(401, "Valid voice session credentials are required.")
    now = _now()
    row = db.scalar(
        select(VoiceSession).where(VoiceSession.session_token_hash == _token_hash(token))
    )
    if row is None or row.revoked_at is not None:
        raise HTTPException(401, "Valid voice session credentials are required.")
    user = db.get(User, row.user_id)
    if user is None or not user.is_active:
        raise HTTPException(401, "Valid voice session credentials are required.")
    if row.expires_at <= now:
        raise HTTPException(401, "Voice session credentials have expired.")
    return row.user_id


def bind_voice_runner_token(
    db: Session,
    user_id: int,
    session_token: str,
    runner_token: str,
) -> None:
    if not runner_token.strip():
        raise HTTPException(400, "A runner session token is required.")
    row = db.scalar(
        select(VoiceSession).where(
            VoiceSession.session_token_hash == _token_hash(session_token),
            VoiceSession.user_id == user_id,
            VoiceSession.revoked_at.is_(None),
        )
    )
    if row is None:
        raise HTTPException(404, "Voice session not found.")
    row.runner_token_hash = _token_hash(runner_token)
    db.commit()


def revoke_voice_session(db: Session, user_id: int, session_token: str) -> None:
    if not session_token.strip():
        raise HTTPException(400, "A voice session token is required.")
    row = db.scalar(
        select(VoiceSession).where(
            VoiceSession.session_token_hash == _token_hash(session_token),
            VoiceSession.user_id == user_id,
            VoiceSession.revoked_at.is_(None),
        )
    )
    if row is None:
        raise HTTPException(404, "Voice session not found.")
    row.revoked_at = _now()
    db.commit()


def verify_voice_runner_token(db: Session, runner_token: str) -> int:
    if not runner_token:
        raise HTTPException(401, "Valid voice session credentials are required.")
    now = _now()
    row = db.scalar(
        select(VoiceSession).where(
            VoiceSession.runner_token_hash == _token_hash(runner_token)
        )
    )
    if row is None or row.revoked_at is not None:
        raise HTTPException(401, "Valid voice session credentials are required.")
    user = db.get(User, row.user_id)
    if user is None or not user.is_active:
        raise HTTPException(401, "Valid voice session credentials are required.")
    if row.expires_at <= now:
        raise HTTPException(401, "Voice session credentials have expired.")
    return row.user_id


def issue_recovery_token(db: Session, email: str) -> str | None:
    user = db.scalar(
        select(User).where(User.email == normalize_email(email)).with_for_update()
    )
    if user is None or not user.is_active:
        return None
    token = secrets.token_urlsafe(32)
    now = _now()
    expires = now + timedelta(
        minutes=_configured_positive_int(
            "HELPMATE_RECOVERY_TOKEN_EXPIRE_MINUTES", 30, maximum=120
        )
    )
    for row in db.scalars(
        select(AccountRecoveryToken).where(
            AccountRecoveryToken.user_id == user.id,
            AccountRecoveryToken.used_at.is_(None),
        )
    ).all():
        db.delete(row)
    db.flush()
    db.add(
        AccountRecoveryToken(
            user_id=user.id,
            token_hash=_token_hash(token),
            expires_at=expires,
            used_at=None,
            created_at=now,
        )
    )
    db.commit()
    return token


def confirm_recovery_token(db: Session, token: str, new_password: str) -> None:
    validate_password(new_password)
    now = _now()
    row = db.scalar(
        select(AccountRecoveryToken).where(
            AccountRecoveryToken.token_hash == _token_hash(token)
        ).with_for_update()
    )
    if row is None or row.used_at is not None:
        raise HTTPException(400, "Recovery token is invalid or already used.")
    if row.expires_at <= now:
        raise HTTPException(400, "Recovery token has expired.")
    user = db.get(User, row.user_id)
    if user is None:
        raise HTTPException(400, "Recovery token is invalid.")
    row.used_at = now
    user.password_hash = password_hasher.hash(new_password)
    user.access_session_version += 1
    user.updated_at = now
    refresh_rows = db.scalars(
        select(RefreshToken).where(
            RefreshToken.user_id == user.id,
            RefreshToken.revoked_at.is_(None),
        )
    ).all()
    for refresh_row in refresh_rows:
        refresh_row.revoked_at = now
    for voice_session in db.scalars(
        select(VoiceSession).where(
            VoiceSession.user_id == user.id,
            VoiceSession.revoked_at.is_(None),
        )
    ).all():
        voice_session.revoked_at = now
    db.commit()
