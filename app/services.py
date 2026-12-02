from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from fastapi import HTTPException, status
from sqlalchemy import (
    CheckConstraint,
    Column,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    create_engine,
    event,
    text,
)
from sqlalchemy.engine import Connection, Engine, URL

MAX_ACTIVE_TASKS = 50

metadata = MetaData()
users = Table(
    "users",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("name", Text, nullable=False),
    Column("email", Text, nullable=False, unique=True),
    Column("password_hash", Text, nullable=False),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
)
tasks = Table(
    "tasks",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("title", Text, nullable=False),
    Column("description", Text, nullable=False, server_default=""),
    Column("due_date", Text),
    Column("status", Text, nullable=False, server_default="planned"),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    CheckConstraint("length(title) BETWEEN 1 AND 200", name="ck_tasks_title_length"),
    CheckConstraint(
        "status IN ('planned', 'in_progress', 'done')", name="ck_tasks_status"
    ),
)
Index("ix_tasks_status", tasks.c.status)
Index("ix_tasks_due_date", tasks.c.due_date)


def create_database_engine(database_url: str) -> Engine:
    if database_url.startswith("postgres://"):
        database_url = "postgresql+psycopg://" + database_url[len("postgres://") :]
    elif database_url.startswith("postgresql://"):
        database_url = "postgresql+psycopg://" + database_url[len("postgresql://") :]
    elif "://" not in database_url and database_url != ":memory:":
        Path(database_url).parent.mkdir(parents=True, exist_ok=True)
        database_url = URL.create("sqlite", database=database_url)
    elif database_url == ":memory:":
        database_url = URL.create("sqlite", database=":memory:")

    engine = create_engine(database_url, pool_pre_ping=True)
    if engine.dialect.name == "sqlite":
        @event.listens_for(engine, "connect")
        def configure_sqlite(connection, _connection_record) -> None:
            connection.create_function(
                "unicode_contains",
                2,
                lambda value, term: int(
                    value is not None
                    and term is not None
                    and term.casefold() in value.casefold()
                ),
                deterministic=True,
            )
            connection.execute("PRAGMA foreign_keys=ON")
    return engine


@contextmanager
def get_connection(engine: Engine) -> Iterator[Connection]:
    with engine.connect() as connection:
        try:
            yield connection
        finally:
            if connection.in_transaction():
                connection.rollback()


def initialize_database(engine: Engine) -> None:
    metadata.create_all(engine)
    if engine.dialect.name == "postgresql":
        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    CREATE OR REPLACE FUNCTION unicode_contains(
                        target_text TEXT, search_term TEXT
                    )
                    RETURNS INTEGER
                    LANGUAGE SQL
                    IMMUTABLE
                    PARALLEL SAFE
                    AS $$
                        SELECT CASE
                            WHEN target_text IS NULL OR search_term IS NULL THEN 0
                            WHEN strpos(lower(target_text), lower(search_term)) > 0 THEN 1
                            ELSE 0
                        END
                    $$
                    """
                )
            )


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _task_values(task: Any) -> dict[str, Any]:
    return dict(task)


@contextmanager
def _write_transaction(
    connection: Connection, lock_tasks: bool = False
) -> Iterator[None]:
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        transaction = connection.get_transaction()
    else:
        transaction = connection.begin()
        if lock_tasks and connection.dialect.name == "postgresql":
            connection.execute(text("LOCK TABLE tasks IN SHARE ROW EXCLUSIVE MODE"))

    try:
        yield
    except Exception:
        if transaction is not None and transaction.is_active:
            transaction.rollback()
        raise
    else:
        if transaction is not None and transaction.is_active:
            transaction.commit()


def _normalize_title(title: str) -> str:
    normalized_title = title.strip()
    if not normalized_title:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Название задачи не может быть пустым.",
        )
    return normalized_title


def _ensure_active_task_limit(
    connection: Connection,
    task_status: str,
    excluding_task_id: int | None = None,
) -> None:
    if task_status == "done":
        return

    query = "SELECT COUNT(*) FROM tasks WHERE status != 'done'"
    parameters: dict[str, int] = {}
    if excluding_task_id is not None:
        query += " AND id != :task_id"
        parameters["task_id"] = excluding_task_id

    active_count = connection.execute(text(query), parameters).scalar_one()
    if active_count >= MAX_ACTIVE_TASKS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Достигнут лимит в 50 активных задач. Завершите задачу перед добавлением новой.",
        )


def _task_list_filter(
    task_status: str | None, search: str | None
) -> tuple[str, dict[str, str]]:
    conditions = []
    parameters: dict[str, str] = {}
    if task_status is not None:
        conditions.append("status = :status")
        parameters["status"] = task_status
    if search and search.strip():
        conditions.append(
            "(unicode_contains(title, :search) = 1 "
            "OR unicode_contains(description, :search) = 1)"
        )
        parameters["search"] = search.strip()
    where_clause = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    return where_clause, parameters


def count_tasks(
    connection: Connection,
    task_status: str | None = None,
    search: str | None = None,
) -> int:
    where_clause, parameters = _task_list_filter(task_status, search)
    return connection.execute(
        text(f"SELECT COUNT(*) FROM tasks{where_clause}"), parameters
    ).scalar_one()


def list_tasks(
    connection: Connection,
    task_status: str | None = None,
    limit: int = 20,
    offset: int = 0,
    sort_by: str = "created_at",
    order: str = "desc",
    search: str | None = None,
) -> list[dict[str, Any]]:
    sort_columns = {
        "created_at": "created_at",
        "updated_at": "updated_at",
        "due_date": "due_date",
        "title": "title",
    }
    sort_column = sort_columns[sort_by]
    sort_direction = "ASC" if order == "asc" else "DESC"
    where_clause, parameters = _task_list_filter(task_status, search)
    if sort_by == "due_date":
        ordering = (
            f"CASE WHEN due_date IS NULL THEN 1 ELSE 0 END ASC, "
            f"{sort_column} {sort_direction}, id {sort_direction}"
        )
    else:
        ordering = f"{sort_column} {sort_direction}, id {sort_direction}"
    parameters.update({"limit": limit, "offset": offset})
    rows = connection.execute(
        text(
            f"SELECT * FROM tasks{where_clause} "
            f"ORDER BY {ordering} LIMIT :limit OFFSET :offset"
        ),
        parameters,
    ).mappings()
    return [_task_values(row) for row in rows]


def create_task(connection: Connection, task: dict[str, Any]) -> dict[str, Any]:
    title = _normalize_title(task["title"])
    with _write_transaction(connection, lock_tasks=True):
        _ensure_active_task_limit(connection, task["status"])
        timestamp = _utc_now()
        task_id = connection.execute(
            text(
                """
                INSERT INTO tasks
                    (title, description, due_date, status, created_at, updated_at)
                VALUES
                    (:title, :description, :due_date, :status, :created_at, :updated_at)
                RETURNING id
                """
            ),
            {
                "title": title,
                "description": task["description"],
                "due_date": task["due_date"].isoformat() if task["due_date"] else None,
                "status": task["status"],
                "created_at": timestamp,
                "updated_at": timestamp,
            },
        ).scalar_one()
    return get_task(connection, task_id)


def get_task(connection: Connection, task_id: int) -> dict[str, Any]:
    row = connection.execute(
        text("SELECT * FROM tasks WHERE id = :task_id"), {"task_id": task_id}
    ).mappings().one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Задача не найдена.")
    return _task_values(row)


def replace_task(
    connection: Connection, task_id: int, task: dict[str, Any]
) -> dict[str, Any]:
    title = _normalize_title(task["title"])
    with _write_transaction(connection, lock_tasks=True):
        existing = connection.execute(
            text("SELECT id FROM tasks WHERE id = :task_id"), {"task_id": task_id}
        ).first()
        if existing is None:
            raise HTTPException(status_code=404, detail="Задача не найдена.")
        _ensure_active_task_limit(connection, task["status"], excluding_task_id=task_id)
        connection.execute(
            text(
                """
                UPDATE tasks
                SET title = :title, description = :description, due_date = :due_date,
                    status = :status, updated_at = :updated_at
                WHERE id = :task_id
                """
            ),
            {
                "title": title,
                "description": task["description"],
                "due_date": task["due_date"].isoformat() if task["due_date"] else None,
                "status": task["status"],
                "updated_at": _utc_now(),
                "task_id": task_id,
            },
        )
    return get_task(connection, task_id)


def update_task(
    connection: Connection, task_id: int, changes: dict[str, Any]
) -> dict[str, Any]:
    if not changes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Укажите хотя бы одно поле для изменения.",
        )
    if "title" in changes:
        if changes["title"] is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Название задачи не может быть пустым.",
            )
        changes["title"] = _normalize_title(changes["title"])
    if changes.get("description") is None and "description" in changes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Описание должно быть строкой.",
        )
    if changes.get("status") is None and "status" in changes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Укажите допустимый статус задачи.",
        )
    if "due_date" in changes:
        changes["due_date"] = (
            changes["due_date"].isoformat() if changes["due_date"] else None
        )

    with _write_transaction(connection, lock_tasks=True):
        existing = connection.execute(
            text("SELECT status FROM tasks WHERE id = :task_id"),
            {"task_id": task_id},
        ).mappings().one_or_none()
        if existing is None:
            raise HTTPException(status_code=404, detail="Задача не найдена.")
        new_status = changes.get("status", existing["status"])
        _ensure_active_task_limit(connection, new_status, excluding_task_id=task_id)

        assignments = ", ".join(f"{field} = :{field}" for field in changes)
        values = {**changes, "updated_at": _utc_now(), "task_id": task_id}
        connection.execute(
            text(
                f"UPDATE tasks SET {assignments}, updated_at = :updated_at "
                "WHERE id = :task_id"
            ),
            values,
        )
    return get_task(connection, task_id)


def delete_task(connection: Connection, task_id: int) -> None:
    with _write_transaction(connection, lock_tasks=True):
        result = connection.execute(
            text("DELETE FROM tasks WHERE id = :task_id"), {"task_id": task_id}
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Задача не найдена.")


def get_study_focus(connection: Connection) -> dict[str, Any]:
    row = connection.execute(
        text(
            """
            SELECT * FROM tasks
            WHERE status != 'done'
            ORDER BY
                CASE WHEN due_date IS NULL THEN 1 ELSE 0 END,
                due_date ASC,
                CASE WHEN status = 'in_progress' THEN 0 ELSE 1 END,
                created_at ASC,
                id ASC
            LIMIT 1
            """
        )
    ).mappings().one_or_none()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail="Нет активных задач, для которых можно выбрать фокус.",
        )

    task = _task_values(row)
    stored_due_date = task["due_date"]
    due_date = (
        date.fromisoformat(stored_due_date)
        if isinstance(stored_due_date, str)
        else stored_due_date
    )
    if due_date is not None and due_date <= date.today():
        reason = "Дедлайн этой задачи уже наступил или наступает сегодня."
    elif task["status"] == "in_progress":
        reason = "Задача уже начата — продолжите её."
    elif due_date is not None:
        reason = "У этой активной задачи самый близкий дедлайн."
    else:
        reason = "У задачи нет дедлайна; она выбрана после задач со сроком."
    return {"task": task, "reason": reason}
