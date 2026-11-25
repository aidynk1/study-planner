import os
from datetime import datetime, timedelta, timezone
from typing import Any
import sqlite3

import bcrypt
import jwt
from dotenv import load_dotenv
from fastapi import HTTPException, status
from pydantic import BaseModel, Field

load_dotenv()

SECRET_KEY = os.getenv(
    "SECRET_KEY", "study-planner-development-secret-key-2026"
)
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60


class RegisterRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class LoginRequest(BaseModel):
    email: str | None = Field(default=None, min_length=3, max_length=254)
    username: str | None = Field(default=None, min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)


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


def register_user(connection: sqlite3.Connection, payload: RegisterRequest) -> dict[str, Any]:
    name = payload.name.strip()
    email = payload.email.strip().lower()
    if not name:
        raise HTTPException(status_code=422, detail="Имя не может быть пустым.")
    if "@" not in email:
        raise HTTPException(status_code=422, detail="Укажите корректный email.")

    existing = connection.execute(
        "SELECT id FROM users WHERE email = ?", (email,)
    ).fetchone()
    if existing is not None:
        raise HTTPException(status_code=409, detail="Пользователь с таким email уже существует.")

    password_hash = bcrypt.hashpw(
        payload.password.encode("utf-8"), bcrypt.gensalt()
    ).decode("utf-8")
    timestamp = _utc_now()
    cursor = connection.execute(
        """
        INSERT INTO users (name, email, password_hash, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (name, email, password_hash, timestamp, timestamp),
    )
    connection.commit()
    row = connection.execute(
        "SELECT id, name, email, created_at, updated_at FROM users WHERE id = ?",
        (cursor.lastrowid,),
    ).fetchone()
    return dict(row)


def authenticate_user(
    connection: sqlite3.Connection, email: str, password: str
) -> dict[str, Any] | None:
    row = connection.execute(
        "SELECT * FROM users WHERE email = ?", (email.strip().lower(),)
    ).fetchone()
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
        SECRET_KEY,
        algorithm=ALGORITHM,
    )


def get_current_user(
    connection: sqlite3.Connection, authorization: str | None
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
        payload = jwt.decode(token.strip(), SECRET_KEY, algorithms=[ALGORITHM])
        user_id = int(payload["sub"])
    except (jwt.PyJWTError, KeyError, TypeError, ValueError):
        raise credentials_error

    row = connection.execute(
        "SELECT id, name, email, created_at, updated_at FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()
    if row is None:
        raise credentials_error
    return dict(row)
