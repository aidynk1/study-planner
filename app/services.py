from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from fastapi import HTTPException, status
from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    create_engine,
    event,
    inspect,
    text,
)
from sqlalchemy.engine import Connection, Engine, URL
from sqlalchemy.exc import IntegrityError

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
    Column("user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("title", Text, nullable=False),
    Column("description", Text, nullable=False, server_default=""),
    Column("due_date", Text),
    Column("status", Text, nullable=False, server_default="planned"),
    Column("study_seconds", Integer, nullable=False, server_default="0"),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    CheckConstraint("length(title) BETWEEN 1 AND 200", name="ck_tasks_title_length"),
    CheckConstraint(
        "status IN ('planned', 'in_progress', 'done')", name="ck_tasks_status"
    ),
)
Index("ix_tasks_user_status", tasks.c.user_id, tasks.c.status)
Index("ix_tasks_due_date", tasks.c.due_date)

study_sessions = Table(
    "study_sessions",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("task_id", Integer, ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True),
    Column("status", Text, nullable=False),
    Column("started_at", Text, nullable=False),
    Column("accumulated_seconds", Integer, nullable=False, server_default="0"),
    Column("last_resumed_at", Text),
    Column("ended_at", Text),
    CheckConstraint(
        "status IN ('running', 'paused', 'completed')",
        name="ck_study_sessions_status",
    ),
)
Index(
    "uq_study_sessions_one_active_per_user",
    study_sessions.c.user_id,
    unique=True,
    sqlite_where=text("status IN ('running', 'paused')"),
    postgresql_where=text("status IN ('running', 'paused')"),
)
Index(
    "ix_study_sessions_user_started",
    study_sessions.c.user_id,
    study_sessions.c.started_at,
)

study_session_segments = Table(
    "study_session_segments",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column(
        "session_id",
        Integer,
        ForeignKey("study_sessions.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("started_at", Text, nullable=False),
    Column("ended_at", Text, nullable=False),
)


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


def initialize_database(engine: Engine, *, allow_unowned_tasks: bool = False) -> None:
    metadata.create_all(engine)
    task_columns = {
        column["name"] for column in inspect(engine).get_columns("tasks")
    }
    with engine.begin() as connection:
        if "user_id" not in task_columns:
            connection.execute(
                text(
                    "ALTER TABLE tasks ADD COLUMN user_id INTEGER "
                    "REFERENCES users(id) ON DELETE CASCADE"
                )
            )
        if "study_seconds" not in task_columns:
            connection.execute(
                text(
                    "ALTER TABLE tasks ADD COLUMN study_seconds "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            )
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_tasks_user_status "
                "ON tasks (user_id, status)"
            )
        )
        unowned_task_count = connection.execute(
            text("SELECT COUNT(*) FROM tasks WHERE user_id IS NULL")
        ).scalar_one()
    if unowned_task_count and not allow_unowned_tasks:
        raise RuntimeError(
            f"Found {unowned_task_count} task(s) without an owner. "
            "Run migrate_legacy_tasks.py with an explicit account email before startup."
        )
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


def assign_legacy_tasks(connection: Connection, user_id: int) -> int:
    with _write_transaction(connection, lock_table="tasks"):
        owner_exists = connection.execute(
            text("SELECT id FROM users WHERE id = :user_id"),
            {"user_id": user_id},
        ).first()
        if owner_exists is None:
            raise ValueError("The specified legacy task owner does not exist.")
        unowned_count = connection.execute(
            text("SELECT COUNT(*) FROM tasks WHERE user_id IS NULL")
        ).scalar_one()
        connection.execute(
            text(
                "UPDATE tasks SET user_id = :user_id WHERE user_id IS NULL"
            ),
            {"user_id": user_id},
        )
    return unowned_count


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _task_values(task: Any) -> dict[str, Any]:
    return dict(task)


@contextmanager
def _write_transaction(
    connection: Connection, lock_table: str | None = None
) -> Iterator[None]:
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        transaction = connection.get_transaction()
    else:
        transaction = connection.begin()
        if lock_table and connection.dialect.name == "postgresql":
            if lock_table not in {"tasks", "study_sessions"}:
                raise ValueError(f"Unsupported lock table: {lock_table}")
            connection.execute(
                text(f"LOCK TABLE {lock_table} IN SHARE ROW EXCLUSIVE MODE")
            )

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
    user_id: int,
    task_status: str,
    excluding_task_id: int | None = None,
) -> None:
    if task_status == "done":
        return

    query = "SELECT COUNT(*) FROM tasks WHERE user_id = :user_id AND status != 'done'"
    parameters: dict[str, int] = {"user_id": user_id}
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
    user_id: int, task_status: str | None, search: str | None
) -> tuple[str, dict[str, Any]]:
    conditions = ["user_id = :user_id"]
    parameters: dict[str, Any] = {"user_id": user_id}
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
    user_id: int,
    task_status: str | None = None,
    search: str | None = None,
) -> int:
    where_clause, parameters = _task_list_filter(user_id, task_status, search)
    return connection.execute(
        text(f"SELECT COUNT(*) FROM tasks{where_clause}"), parameters
    ).scalar_one()


def list_tasks(
    connection: Connection,
    user_id: int,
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
    where_clause, parameters = _task_list_filter(user_id, task_status, search)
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


def create_task(
    connection: Connection, user_id: int, task: dict[str, Any]
) -> dict[str, Any]:
    title = _normalize_title(task["title"])
    with _write_transaction(connection, lock_table="tasks"):
        _ensure_active_task_limit(connection, user_id, task["status"])
        timestamp = _utc_now()
        task_id = connection.execute(
            text(
                """
                INSERT INTO tasks
                    (user_id, title, description, due_date, status, created_at, updated_at)
                VALUES
                    (:user_id, :title, :description, :due_date, :status, :created_at, :updated_at)
                RETURNING id
                """
            ),
            {
                "user_id": user_id,
                "title": title,
                "description": task["description"],
                "due_date": task["due_date"].isoformat() if task["due_date"] else None,
                "status": task["status"],
                "created_at": timestamp,
                "updated_at": timestamp,
            },
        ).scalar_one()
    return get_task(connection, user_id, task_id)


def get_task(connection: Connection, user_id: int, task_id: int) -> dict[str, Any]:
    row = connection.execute(
        text("SELECT * FROM tasks WHERE id = :task_id AND user_id = :user_id"),
        {"task_id": task_id, "user_id": user_id},
    ).mappings().one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Задача не найдена.")
    return _task_values(row)


def replace_task(
    connection: Connection, user_id: int, task_id: int, task: dict[str, Any]
) -> dict[str, Any]:
    title = _normalize_title(task["title"])
    with _write_transaction(connection, lock_table="tasks"):
        existing = connection.execute(
            text("SELECT id FROM tasks WHERE id = :task_id AND user_id = :user_id"),
            {"task_id": task_id, "user_id": user_id},
        ).first()
        if existing is None:
            raise HTTPException(status_code=404, detail="Задача не найдена.")
        _ensure_active_task_limit(
            connection, user_id, task["status"], excluding_task_id=task_id
        )
        connection.execute(
            text(
                """
                UPDATE tasks
                SET title = :title, description = :description, due_date = :due_date,
                    status = :status, updated_at = :updated_at
                WHERE id = :task_id AND user_id = :user_id
                """
            ),
            {
                "title": title,
                "description": task["description"],
                "due_date": task["due_date"].isoformat() if task["due_date"] else None,
                "status": task["status"],
                "updated_at": _utc_now(),
                "task_id": task_id,
                "user_id": user_id,
            },
        )
    return get_task(connection, user_id, task_id)


def update_task(
    connection: Connection, user_id: int, task_id: int, changes: dict[str, Any]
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

    with _write_transaction(connection, lock_table="tasks"):
        existing = connection.execute(
            text("SELECT status FROM tasks WHERE id = :task_id AND user_id = :user_id"),
            {"task_id": task_id, "user_id": user_id},
        ).mappings().one_or_none()
        if existing is None:
            raise HTTPException(status_code=404, detail="Задача не найдена.")
        new_status = changes.get("status", existing["status"])
        _ensure_active_task_limit(
            connection, user_id, new_status, excluding_task_id=task_id
        )

        assignments = ", ".join(f"{field} = :{field}" for field in changes)
        values = {
            **changes,
            "updated_at": _utc_now(),
            "task_id": task_id,
            "user_id": user_id,
        }
        connection.execute(
            text(
                f"UPDATE tasks SET {assignments}, updated_at = :updated_at "
                "WHERE id = :task_id AND user_id = :user_id"
            ),
            values,
        )
    return get_task(connection, user_id, task_id)


def delete_task(connection: Connection, user_id: int, task_id: int) -> None:
    with _write_transaction(connection, lock_table="tasks"):
        result = connection.execute(
            text("DELETE FROM tasks WHERE id = :task_id AND user_id = :user_id"),
            {"task_id": task_id, "user_id": user_id},
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Задача не найдена.")


def get_study_focus(connection: Connection, user_id: int) -> dict[str, Any]:
    row = connection.execute(
        text(
            """
            SELECT * FROM tasks
            WHERE user_id = :user_id AND status != 'done'
            ORDER BY
                CASE WHEN due_date IS NULL THEN 1 ELSE 0 END,
                due_date ASC,
                CASE WHEN status = 'in_progress' THEN 0 ELSE 1 END,
                created_at ASC,
                id ASC
            LIMIT 1
            """
        ),
        {"user_id": user_id},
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


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _session_read(row: Any) -> dict[str, Any]:
    session = dict(row)
    elapsed_seconds = session["accumulated_seconds"]
    if session["status"] == "running" and session["last_resumed_at"]:
        elapsed_seconds += max(
            0,
            int(
                (
                    datetime.now(timezone.utc)
                    - _parse_timestamp(session["last_resumed_at"])
                ).total_seconds()
            ),
        )
    session["elapsed_seconds"] = elapsed_seconds
    return session


def get_active_session(
    connection: Connection, user_id: int
) -> dict[str, Any] | None:
    row = connection.execute(
        text(
            """
            SELECT s.*, t.title AS task_title
            FROM study_sessions AS s
            LEFT JOIN tasks AS t
                ON t.id = s.task_id AND t.user_id = s.user_id
            WHERE s.user_id = :user_id AND s.status IN ('running', 'paused')
            LIMIT 1
            """
        ),
        {"user_id": user_id},
    ).mappings().one_or_none()
    return _session_read(row) if row is not None else None


def start_study_session(
    connection: Connection, user_id: int, task_id: int | None = None
) -> dict[str, Any]:
    try:
        with _write_transaction(connection):
            active = connection.execute(
                text(
                    "SELECT id FROM study_sessions "
                    "WHERE user_id = :user_id AND status IN ('running', 'paused')"
                ),
                {"user_id": user_id},
            ).first()
            if active is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="У вас уже есть активная учебная сессия.",
                )

            if task_id is not None:
                task = connection.execute(
                    text(
                        "SELECT status FROM tasks "
                        "WHERE id = :task_id AND user_id = :user_id"
                    ),
                    {"task_id": task_id, "user_id": user_id},
                ).mappings().one_or_none()
                if task is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Задача не найдена.",
                    )
                if task["status"] == "done":
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Нельзя запустить сессию для завершённой задачи.",
                    )

            timestamp = _utc_now()
            session_id = connection.execute(
                text(
                    """
                    INSERT INTO study_sessions
                        (user_id, task_id, status, started_at, accumulated_seconds,
                         last_resumed_at, ended_at)
                    VALUES
                        (:user_id, :task_id, 'running', :started_at, 0,
                         :last_resumed_at, NULL)
                    RETURNING id
                    """
                ),
                {
                    "user_id": user_id,
                    "task_id": task_id,
                    "started_at": timestamp,
                    "last_resumed_at": timestamp,
                },
            ).scalar_one()
            if task_id is not None:
                connection.execute(
                    text(
                        """
                        UPDATE tasks
                        SET status = 'in_progress', updated_at = :updated_at
                        WHERE id = :task_id AND user_id = :user_id
                          AND status = 'planned'
                        """
                    ),
                    {
                        "updated_at": timestamp,
                        "task_id": task_id,
                        "user_id": user_id,
                    },
                )
    except IntegrityError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="У вас уже есть активная учебная сессия.",
        )

    session = get_active_session(connection, user_id)
    if session is None or session["id"] != session_id:
        raise RuntimeError("The newly created study session could not be loaded.")
    return session


def _get_owned_active_session(
    connection: Connection, user_id: int, session_id: int
) -> Any:
    row_lock = " FOR UPDATE" if connection.dialect.name == "postgresql" else ""
    row = connection.execute(
        text(
            f"""
            SELECT * FROM study_sessions
            WHERE id = :session_id AND user_id = :user_id
              AND status IN ('running', 'paused')
            {row_lock}
            """
        ),
        {"session_id": session_id, "user_id": user_id},
    ).mappings().one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Активная учебная сессия не найдена.",
        )
    return row


def _close_running_segment(
    connection: Connection, session: Any, ended_at: str
) -> int:
    resumed_at = session["last_resumed_at"]
    if not resumed_at:
        return 0
    duration = max(
        0,
        int(
            (
                _parse_timestamp(ended_at) - _parse_timestamp(resumed_at)
            ).total_seconds()
        ),
    )
    if duration:
        connection.execute(
            text(
                """
                INSERT INTO study_session_segments
                    (session_id, started_at, ended_at)
                VALUES (:session_id, :started_at, :ended_at)
                """
            ),
            {
                "session_id": session["id"],
                "started_at": resumed_at,
                "ended_at": ended_at,
            },
        )
    return duration


def pause_study_session(
    connection: Connection, user_id: int, session_id: int
) -> dict[str, Any]:
    with _write_transaction(connection):
        session = _get_owned_active_session(connection, user_id, session_id)
        if session["status"] != "running":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Сессия уже приостановлена.",
            )
        timestamp = _utc_now()
        added_seconds = _close_running_segment(connection, session, timestamp)
        connection.execute(
            text(
                """
                UPDATE study_sessions
                SET status = 'paused',
                    accumulated_seconds = accumulated_seconds + :added_seconds,
                    last_resumed_at = NULL
                WHERE id = :session_id AND user_id = :user_id
                """
            ),
            {
                "added_seconds": added_seconds,
                "session_id": session_id,
                "user_id": user_id,
            },
        )
    session = get_active_session(connection, user_id)
    if session is None:
        raise RuntimeError("The paused study session could not be loaded.")
    return session


def resume_study_session(
    connection: Connection, user_id: int, session_id: int
) -> dict[str, Any]:
    with _write_transaction(connection):
        session = _get_owned_active_session(connection, user_id, session_id)
        if session["status"] != "paused":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Сессия уже запущена.",
            )
        connection.execute(
            text(
                """
                UPDATE study_sessions
                SET status = 'running', last_resumed_at = :resumed_at
                WHERE id = :session_id AND user_id = :user_id
                """
            ),
            {
                "resumed_at": _utc_now(),
                "session_id": session_id,
                "user_id": user_id,
            },
        )
    session = get_active_session(connection, user_id)
    if session is None:
        raise RuntimeError("The resumed study session could not be loaded.")
    return session


def complete_study_session(
    connection: Connection, user_id: int, session_id: int
) -> dict[str, Any]:
    with _write_transaction(connection):
        session = _get_owned_active_session(connection, user_id, session_id)
        timestamp = _utc_now()
        added_seconds = _close_running_segment(connection, session, timestamp)
        final_seconds = session["accumulated_seconds"] + added_seconds
        connection.execute(
            text(
                """
                UPDATE study_sessions
                SET status = 'completed',
                    accumulated_seconds = :accumulated_seconds,
                    last_resumed_at = NULL,
                    ended_at = :ended_at
                WHERE id = :session_id AND user_id = :user_id
                """
            ),
            {
                "accumulated_seconds": final_seconds,
                "ended_at": timestamp,
                "session_id": session_id,
                "user_id": user_id,
            },
        )
        if session["task_id"] is not None:
            connection.execute(
                text(
                    """
                    UPDATE tasks
                    SET study_seconds = study_seconds + :added_seconds,
                        updated_at = :updated_at
                    WHERE id = :task_id AND user_id = :user_id
                    """
                ),
                {
                    "added_seconds": final_seconds,
                    "updated_at": timestamp,
                    "task_id": session["task_id"],
                    "user_id": user_id,
                },
            )
    return {
        "id": session_id,
        "task_id": session["task_id"],
        "task_title": _task_title(connection, session["task_id"], user_id),
        "status": "completed",
        "started_at": session["started_at"],
        "accumulated_seconds": final_seconds,
        "last_resumed_at": None,
        "ended_at": timestamp,
        "elapsed_seconds": final_seconds,
    }


def _task_title(
    connection: Connection, task_id: int | None, user_id: int
) -> str | None:
    if task_id is None:
        return None
    return connection.execute(
        text("SELECT title FROM tasks WHERE id = :task_id AND user_id = :user_id"),
        {"task_id": task_id, "user_id": user_id},
    ).scalar_one_or_none()


def get_today_study_seconds(
    connection: Connection,
    user_id: int,
    local_date: date,
    day_start: datetime,
    next_day_start: datetime,
) -> dict[str, Any]:
    if day_start.tzinfo is None or next_day_start.tzinfo is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Начало и конец дня должны содержать часовой пояс.",
        )
    start = day_start.astimezone(timezone.utc)
    end = next_day_start.astimezone(timezone.utc)
    if end <= start or (end - start).total_seconds() > 26 * 60 * 60:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Указан некорректный диапазон локального дня.",
        )

    rows = connection.execute(
        text(
            """
            SELECT segment.started_at, segment.ended_at
            FROM study_session_segments AS segment
            JOIN study_sessions AS session ON session.id = segment.session_id
            WHERE session.user_id = :user_id
              AND session.status = 'completed'
              AND segment.started_at < :day_end
              AND segment.ended_at > :day_start
            """
        ),
        {
            "user_id": user_id,
            "day_start": start.isoformat(),
            "day_end": end.isoformat(),
        },
    ).mappings()
    seconds = 0
    for row in rows:
        segment_start = max(_parse_timestamp(row["started_at"]), start)
        segment_end = min(_parse_timestamp(row["ended_at"]), end)
        if segment_end > segment_start:
            seconds += int((segment_end - segment_start).total_seconds())
    return {"date": local_date.isoformat(), "seconds": seconds}
