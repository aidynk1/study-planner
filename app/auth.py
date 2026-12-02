import os
from datetime import datetime, timedelta, timezone
from typing import Any

import bcrypt
import jwt
from dotenv import load_dotenv
from fastapi import HTTPException, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

load_dotenv()

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60


def get_secret_key() -> str:
    secret_key = os.getenv("SECRET_KEY", "")
    if len(secret_key) < 32:
        raise RuntimeError(
            "SECRET_KEY must be configured with at least 32 characters."
        )
    return secret_key


def validate_secret_key() -> None:
    get_secret_key()


class RegisterRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)

    @field_validator("password")
    @classmethod
    def validate_password_length(cls, password: str) -> str:
        if len(password.encode("utf-8")) > 72:
            raise ValueError("Пароль не должен превышать 72 байта.")
        return password


class LoginRequest(BaseModel):
    email: str | None = Field(default=None, min_length=3, max_length=254)
    username: str | None = Field(default=None, min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)

    @field_validator("password")
    @classmethod
    def validate_password_length(cls, password: str) -> str:
        if len(password.encode("utf-8")) > 72:
            raise ValueError("Пароль не должен превышать 72 байта.")
        return password


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserRead(BaseModel):
    id: int
    name: str
    email: str
    created_at: datetime
    updated_at: datetime


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def register_user(
    connection: Connection, payload: RegisterRequest
) -> dict[str, Any]:
    name = payload.name.strip()
    email = payload.email.strip().lower()
    if not name:
        raise HTTPException(status_code=422, detail="Имя не может быть пустым.")
    if "@" not in email:
        raise HTTPException(status_code=422, detail="Укажите корректный email.")

    existing = connection.execute(
        text("SELECT id FROM users WHERE email = :email"), {"email": email}
    ).first()
    if existing is not None:
        raise HTTPException(
            status_code=409, detail="Пользователь с таким email уже существует."
        )
    connection.rollback()

    password_hash = bcrypt.hashpw(
        payload.password.encode("utf-8"), bcrypt.gensalt()
    ).decode("utf-8")
    timestamp = _utc_now()
    try:
        with connection.begin():
            user_id = connection.execute(
                text(
                    """
                    INSERT INTO users
                        (name, email, password_hash, created_at, updated_at)
                    VALUES
                        (:name, :email, :password_hash, :created_at, :updated_at)
                    RETURNING id
                    """
                ),
                {
                    "name": name,
                    "email": email,
                    "password_hash": password_hash,
                    "created_at": timestamp,
                    "updated_at": timestamp,
                },
            ).scalar_one()
    except IntegrityError:
        existing = connection.execute(
            text("SELECT id FROM users WHERE email = :email"), {"email": email}
        ).first()
        if existing is None:
            raise
        raise HTTPException(
            status_code=409,
            detail="Пользователь с таким email уже существует.",
        )
    row = connection.execute(
        text(
            "SELECT id, name, email, created_at, updated_at "
            "FROM users WHERE id = :user_id"
        ),
        {"user_id": user_id},
    ).mappings().one()
    return dict(row)


def authenticate_user(
    connection: Connection, email: str, password: str
) -> dict[str, Any] | None:
    if len(password.encode("utf-8")) > 72:
        return None
    row = connection.execute(
        text("SELECT * FROM users WHERE email = :email"),
        {"email": email.strip().lower()},
    ).mappings().one_or_none()
    if row is None:
        return None
    if not bcrypt.checkpw(
        password.encode("utf-8"), row["password_hash"].encode("utf-8")
    ):
        return None
    return dict(row)


def create_access_token(user_id: int) -> str:
    expires = datetime.now(timezone.utc) + timedelta(
        minutes=ACCESS_TOKEN_EXPIRE_MINUTES
    )
    return jwt.encode(
        {"sub": str(user_id), "exp": expires},
        get_secret_key(),
        algorithm=ALGORITHM,
    )


def get_current_user(
    connection: Connection, authorization: str | None
) -> dict[str, Any]:
    credentials_error = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Недействительный или просроченный токен.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not authorization:
        raise credentials_error
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise credentials_error
    try:
        payload = jwt.decode(
            token.strip(), get_secret_key(), algorithms=[ALGORITHM]
        )
        user_id = int(payload["sub"])
    except (jwt.PyJWTError, KeyError, TypeError, ValueError):
        raise credentials_error

    row = connection.execute(
        text(
            "SELECT id, name, email, created_at, updated_at "
            "FROM users WHERE id = :user_id"
        ),
        {"user_id": user_id},
    ).mappings().one_or_none()
    if row is None:
        raise credentials_error
    return dict(row)
