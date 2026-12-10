import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

os.environ["SECRET_KEY"] = "test-only-secret-key-with-at-least-32-chars"

from app import auth, services
from app.auth import RegisterRequest
from app.main import create_app


@contextmanager
def make_client(tmp_path, authenticated=True):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as client:
        if authenticated:
            registered = client.post(
                "/api/auth/register",
                json={
                    "name": "Тестовый пользователь",
                    "email": "default@example.com",
                    "password": "test-password",
                },
            )
            assert registered.status_code == 201
            token = client.post(
                "/api/auth/login",
                json={
                    "email": "default@example.com",
                    "password": "test-password",
                },
            ).json()["access_token"]
            client.headers.update({"Authorization": f"Bearer {token}"})
        yield client


def local_day_query():
    local_now = datetime.now().astimezone()
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    next_day_start = day_start + timedelta(days=1)
    return {
        "local_date": local_now.date().isoformat(),
        "day_start": day_start.isoformat(),
        "next_day_start": next_day_start.isoformat(),
    }


def test_task_crud_and_filter(tmp_path):
    with make_client(tmp_path) as client:
        created = client.post(
            "/api/tasks",
            json={
                "title": "Подготовить доклад",
                "description": "Найти источники",
                "due_date": "2026-11-01",
            },
        )
        assert created.status_code == 201
        task = created.json()
        assert task["title"] == "Подготовить доклад"
        assert task["status"] == "planned"
        assert task["due_date"] == "2026-11-01"

        task_id = task["id"]
        with sqlite3.connect(tmp_path / "test.db") as connection:
            assert connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
        assert client.get(f"/api/tasks/{task_id}").json()["id"] == task_id

        replaced = client.put(
            f"/api/tasks/{task_id}",
            json={
                "title": "Сдать доклад",
                "description": "Добавить выводы",
                "due_date": "2026-11-03",
                "status": "in_progress",
            },
        )
        assert replaced.status_code == 200
        assert replaced.json()["title"] == "Сдать доклад"
        assert replaced.json()["description"] == "Добавить выводы"
        assert replaced.json()["due_date"] == "2026-11-03"
        assert replaced.json()["status"] == "in_progress"
        with sqlite3.connect(tmp_path / "test.db") as connection:
            assert connection.execute(
                "SELECT title FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()[0] == "Сдать доклад"

        replaced_with_defaults = client.put(
            f"/api/tasks/{task_id}", json={"title": "Сданный доклад"}
        )
        assert replaced_with_defaults.status_code == 200
        assert replaced_with_defaults.json()["description"] == ""
        assert replaced_with_defaults.json()["due_date"] is None
        assert replaced_with_defaults.json()["status"] == "planned"

        updated = client.patch(
            f"/api/tasks/{task_id}",
            json={
                "title": "Сдать доклад",
                "status": "in_progress",
                "due_date": None,
            },
        )
        assert updated.status_code == 200
        assert updated.json()["title"] == "Сдать доклад"
        assert updated.json()["status"] == "in_progress"
        assert updated.json()["due_date"] is None
        assert len(client.get("/api/tasks?status=in_progress").json()) == 1
        assert client.get("/api/tasks?status=done").json() == []

        assert client.delete(f"/api/tasks/{task_id}").status_code == 204
        assert client.get(f"/api/tasks/{task_id}").status_code == 404
        with sqlite3.connect(tmp_path / "test.db") as connection:
            assert connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_task_and_timer_endpoints_require_authentication(tmp_path):
    with make_client(tmp_path, authenticated=False) as client:
        assert client.get("/api/tasks").status_code == 401
        assert client.get("/api/tasks/focus").status_code == 401
        assert client.get("/api/study-sessions/active").status_code == 401
        assert client.post("/api/tasks", json={"title": "Закрытая задача"}).status_code == 401
        assert client.post("/api/study-sessions", json={}).status_code == 401


def test_legacy_tasks_require_explicit_owner_migration(tmp_path, monkeypatch):
    database_path = tmp_path / "test.db"
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                due_date TEXT,
                status TEXT NOT NULL DEFAULT 'planned',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO tasks
                (title, description, status, created_at, updated_at)
            VALUES ('Старая общая задача', '', 'planned', '2026-01-01', '2026-01-01')
            """
        )

    with pytest.raises(RuntimeError, match="migrate_legacy_tasks.py"):
        with TestClient(create_app(str(database_path))):
            pass

    engine = services.create_database_engine(str(database_path))
    services.initialize_database(engine, allow_unowned_tasks=True)
    with services.get_connection(engine) as connection:
        auth.register_user(
            connection,
            RegisterRequest(
                name="Владелец архива",
                email="legacy-owner@example.com",
                password="legacy-password",
            ),
        )
    engine.dispose()

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(database_path))
    from migrate_legacy_tasks import migrate_legacy_tasks

    assert migrate_legacy_tasks("legacy-owner@example.com") == 1

    with make_client(tmp_path) as client:
        token = client.post(
            "/api/auth/login",
            json={
                "email": "legacy-owner@example.com",
                "password": "legacy-password",
            },
        ).json()["access_token"]
        response = client.get(
            "/api/tasks",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert [task["title"] for task in response.json()] == [
            "Старая общая задача"
        ]


def test_tasks_and_focus_are_isolated_between_users(tmp_path):
    with make_client(tmp_path) as client:
        own_task = client.post(
            "/api/tasks", json={"title": "Личная задача"}
        ).json()
        registered = client.post(
            "/api/auth/register",
            json={
                "name": "Другой пользователь",
                "email": "other@example.com",
                "password": "other-password",
            },
        )
        assert registered.status_code == 201
        other_token = client.post(
            "/api/auth/login",
            json={"email": "other@example.com", "password": "other-password"},
        ).json()["access_token"]
        other_headers = {"Authorization": f"Bearer {other_token}"}

        assert client.get("/api/tasks", headers=other_headers).json() == []
        assert client.get(
            f"/api/tasks/{own_task['id']}", headers=other_headers
        ).status_code == 404
        assert client.patch(
            f"/api/tasks/{own_task['id']}",
            headers=other_headers,
            json={"title": "Чужая задача"},
        ).status_code == 404
        assert client.delete(
            f"/api/tasks/{own_task['id']}", headers=other_headers
        ).status_code == 404
        assert client.get("/api/tasks/focus", headers=other_headers).status_code == 404

        other_task = client.post(
            "/api/tasks",
            headers=other_headers,
            json={"title": "Задача второго пользователя"},
        ).json()
        assert client.get(
            "/api/tasks/focus", headers=other_headers
        ).json()["task"]["id"] == other_task["id"]
        assert client.get("/api/tasks").json()[0]["id"] == own_task["id"]


def test_study_session_lifecycle_and_daily_total(tmp_path):
    with make_client(tmp_path) as client:
        task = client.post(
            "/api/tasks", json={"title": "Подготовиться к экзамену"}
        ).json()
        started = client.post(
            "/api/study-sessions", json={"task_id": task["id"]}
        )
        assert started.status_code == 201
        session_id = started.json()["id"]
        assert started.json()["status"] == "running"
        assert client.get("/api/study-sessions/active").json()["id"] == session_id
        assert client.post("/api/study-sessions", json={}).status_code == 409
        assert client.get(f"/api/tasks/{task['id']}").json()["status"] == "in_progress"

        first_resume = (
            datetime.now(timezone.utc) - timedelta(seconds=35)
        ).isoformat()
        with sqlite3.connect(tmp_path / "test.db") as connection:
            connection.execute(
                "UPDATE study_sessions SET last_resumed_at = ? WHERE id = ?",
                (first_resume, session_id),
            )
            connection.commit()

        paused = client.post(f"/api/study-sessions/{session_id}/pause")
        assert paused.status_code == 200
        assert paused.json()["status"] == "paused"
        assert paused.json()["elapsed_seconds"] >= 34
        assert client.post("/api/study-sessions", json={}).status_code == 409
        assert client.get(
            "/api/study-sessions/today", params=local_day_query()
        ).json()["seconds"] == 0

        resumed = client.post(f"/api/study-sessions/{session_id}/resume")
        assert resumed.status_code == 200
        assert resumed.json()["status"] == "running"
        second_resume = (
            datetime.now(timezone.utc) - timedelta(seconds=40)
        ).isoformat()
        with sqlite3.connect(tmp_path / "test.db") as connection:
            connection.execute(
                "UPDATE study_sessions SET last_resumed_at = ? WHERE id = ?",
                (second_resume, session_id),
            )
            connection.commit()

        completed = client.post(f"/api/study-sessions/{session_id}/complete")
        assert completed.status_code == 200
        assert completed.json()["status"] == "completed"
        assert completed.json()["accumulated_seconds"] >= 73
        assert client.get("/api/study-sessions/active").json() is None
        assert client.get(f"/api/tasks/{task['id']}").json()["study_seconds"] == (
            completed.json()["accumulated_seconds"]
        )

        today = client.get(
            "/api/study-sessions/today",
            params=local_day_query(),
        )
        assert today.status_code == 200
        assert today.json()["seconds"] >= 73


def test_daily_total_uses_local_midnight_not_utc_midnight(tmp_path):
    with make_client(tmp_path) as client:
        user_id = client.get("/api/auth/me").json()["id"]
        local_timezone = timezone(timedelta(hours=5))
        local_midnight = datetime(2026, 7, 14, tzinfo=local_timezone)
        segment_start = local_midnight - timedelta(seconds=60)
        segment_end = local_midnight + timedelta(seconds=60)
        with sqlite3.connect(tmp_path / "test.db") as connection:
            cursor = connection.execute(
                """
                INSERT INTO study_sessions
                    (user_id, task_id, status, started_at, accumulated_seconds,
                     last_resumed_at, ended_at)
                VALUES (?, NULL, 'completed', ?, 120, NULL, ?)
                """,
                (
                    user_id,
                    segment_start.astimezone(timezone.utc).isoformat(),
                    segment_end.astimezone(timezone.utc).isoformat(),
                ),
            )
            connection.execute(
                """
                INSERT INTO study_session_segments
                    (session_id, started_at, ended_at)
                VALUES (?, ?, ?)
                """,
                (
                    cursor.lastrowid,
                    segment_start.astimezone(timezone.utc).isoformat(),
                    segment_end.astimezone(timezone.utc).isoformat(),
                ),
            )

        current_local_day = client.get(
            "/api/study-sessions/today",
            params={
                "local_date": "2026-07-14",
                "day_start": local_midnight.isoformat(),
                "next_day_start": (local_midnight + timedelta(days=1)).isoformat(),
            },
        )
        previous_local_day = client.get(
            "/api/study-sessions/today",
            params={
                "local_date": "2026-07-13",
                "day_start": (local_midnight - timedelta(days=1)).isoformat(),
                "next_day_start": local_midnight.isoformat(),
            },
        )

        assert current_local_day.json()["seconds"] == 60
        assert previous_local_day.json()["seconds"] == 60


def test_session_and_task_access_are_isolated_between_users(tmp_path):
    with make_client(tmp_path) as client:
        own_task = client.post(
            "/api/tasks", json={"title": "Моя задача"}
        ).json()
        own_session = client.post(
            "/api/study-sessions", json={"task_id": own_task["id"]}
        ).json()

        client.post(
            "/api/auth/register",
            json={
                "name": "Второй",
                "email": "second@example.com",
                "password": "second-password",
            },
        )
        second_token = client.post(
            "/api/auth/login",
            json={"email": "second@example.com", "password": "second-password"},
        ).json()["access_token"]
        second_headers = {"Authorization": f"Bearer {second_token}"}

        assert client.get(
            "/api/study-sessions/active", headers=second_headers
        ).json() is None
        assert client.post(
            f"/api/study-sessions/{own_session['id']}/pause",
            headers=second_headers,
        ).status_code == 404
        assert client.post(
            "/api/study-sessions",
            headers=second_headers,
            json={"task_id": own_task["id"]},
        ).status_code == 404


def test_invalid_task_data_is_rejected(tmp_path):
    with make_client(tmp_path) as client:
        assert client.post("/api/tasks", json={"title": "   "}).status_code == 422
        assert client.post(
            "/api/tasks", json={"title": "Задача", "status": "unknown"}
        ).status_code == 422
        assert client.patch("/api/tasks/999", json={}).status_code == 422
        assert client.put(
            "/api/tasks/999", json={"title": "Несуществующая"}
        ).status_code == 404
        created = client.post("/api/tasks", json={"title": "Задача"}).json()
        task_id = created["id"]
        assert client.patch(
            f"/api/tasks/{task_id}", json={"description": None}
        ).status_code == 422
        assert client.patch(
            f"/api/tasks/{task_id}", json={"status": None}
        ).status_code == 422
        assert client.put(
            f"/api/tasks/{task_id}", json={"title": "   "}
        ).status_code == 422


def test_active_task_limit_is_enforced(tmp_path):
    with make_client(tmp_path) as client:
        task_ids = []
        for task_number in range(50):
            response = client.post(
                "/api/tasks", json={"title": f"Задача {task_number}"}
            )
            assert response.status_code == 201
            task_ids.append(response.json()["id"])

        assert client.post(
            "/api/tasks", json={"title": "Лишняя задача"}
        ).status_code == 409
        assert client.patch(
            f"/api/tasks/{task_ids[0]}", json={"status": "done"}
        ).status_code == 200
        assert client.post(
            "/api/tasks", json={"title": "Новая задача"}
        ).status_code == 201
        assert client.patch(
            f"/api/tasks/{task_ids[0]}", json={"status": "planned"}
        ).status_code == 409


def test_study_focus_prioritizes_earliest_deadline(tmp_path):
    with make_client(tmp_path) as client:
        later_deadline = (date.today() + timedelta(days=20)).isoformat()
        earlier_deadline = (date.today() + timedelta(days=10)).isoformat()
        client.post(
            "/api/tasks",
            json={"title": "Позже", "due_date": later_deadline},
        )
        first = client.post(
            "/api/tasks",
            json={"title": "Ближайший срок", "due_date": earlier_deadline},
        )
        client.post("/api/tasks", json={"title": "Без срока"})

        focus = client.get("/api/tasks/focus")
        assert focus.status_code == 200
        assert focus.json()["task"]["id"] == first.json()["id"]
        assert "близкий дедлайн" in focus.json()["reason"]

        assert client.patch(
            f"/api/tasks/{first.json()['id']}", json={"status": "done"}
        ).status_code == 200
        assert client.get("/api/tasks/focus").json()["task"]["title"] == "Позже"

        assert client.patch(
            "/api/tasks/1", json={"status": "done"}
        ).status_code == 200
        assert client.patch(
            "/api/tasks/3", json={"status": "done"}
        ).status_code == 200
        assert client.get("/api/tasks/focus").status_code == 404


def test_homepage_and_api_documentation_are_available(tmp_path):
    with make_client(tmp_path) as client:
        assert client.get("/").status_code == 200
        homepage = client.get("/").text
        assert "Учебный планер" in homepage
        assert 'id="study-focus"' in homepage
        assert client.get("/docs").status_code == 200
        openapi = client.get("/openapi.json").json()
        for path_item in openapi["paths"].values():
            for method, operation in path_item.items():
                if method in {"get", "post", "put", "patch", "delete"}:
                    assert operation["summary"]
                    assert operation["description"]


def test_jwt_registration_login_and_protected_endpoint(tmp_path):
    with make_client(tmp_path, authenticated=False) as client:
        assert client.get("/api/auth/me").status_code == 401
        assert client.get(
            "/api/auth/me", headers={"Authorization": "Bearer invalid"}
        ).status_code == 401

        registered = client.post(
            "/api/auth/register",
            json={
                "name": "Алия",
                "email": "aliya@example.com",
                "password": "secret-password",
            },
        )
        assert registered.status_code == 201
        assert registered.json()["email"] == "aliya@example.com"
        assert {"password", "password_hash"}.isdisjoint(registered.json())

        duplicate = client.post(
            "/api/auth/register",
            json={
                "name": "Другой студент",
                "email": "ALIYA@example.com",
                "password": "another-password",
            },
        )
        assert duplicate.status_code == 409
        too_long_password = client.post(
            "/api/auth/register",
            json={
                "name": "Длинный пароль",
                "email": "long@example.com",
                "password": "🙂" * 19,
            },
        )
        assert too_long_password.status_code == 422

        logged_in = client.post(
            "/api/auth/login",
            json={"email": "aliya@example.com", "password": "secret-password"},
        )
        assert logged_in.status_code == 200
        token = logged_in.json()["access_token"]

        assert client.post(
            "/api/auth/login",
            json={"email": "aliya@example.com", "password": "wrong-password"},
        ).status_code == 401

        me = client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        assert me.status_code == 200
        assert me.json()["email"] == "aliya@example.com"

        with sqlite3.connect(tmp_path / "test.db") as connection:
            password_hash = connection.execute(
                "SELECT password_hash FROM users WHERE email = ?",
                ("aliya@example.com",),
            ).fetchone()[0]
        assert password_hash != "secret-password"


def test_app_requires_a_strong_jwt_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "short")
    with pytest.raises(RuntimeError, match="at least 32 characters"):
        with TestClient(create_app(str(tmp_path / "test.db"))):
            pass


def test_task_list_pagination_filter_sort_and_search(tmp_path):
    with make_client(tmp_path) as client:
        client.post(
            "/api/tasks",
            json={"title": "Зоология", "description": "Конспект", "status": "planned"},
        )
        client.post(
            "/api/tasks",
            json={"title": "Алгебра", "description": "Подготовить контрольную", "status": "planned"},
        )
        client.post(
            "/api/tasks",
            json={"title": "История", "description": "Конспект", "status": "done"},
        )

        page = client.get(
            "/api/tasks?status=planned&sort_by=title&order=asc&limit=1&offset=1"
        )
        assert page.status_code == 200
        assert [task["title"] for task in page.json()] == ["Зоология"]
        assert page.headers["X-Total-Count"] == "2"

        search = client.get("/api/tasks?search=КОНТРОЛЬНУЮ")
        assert [task["title"] for task in search.json()] == ["Алгебра"]
        assert search.headers["X-Total-Count"] == "1"

        assert client.get("/api/tasks?limit=101").status_code == 422


def test_cors_preflight_allows_frontend_origin(tmp_path):
    with make_client(tmp_path) as client:
        response = client.options(
            "/api/tasks",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
        list_response = client.get(
            "/api/tasks", headers={"Origin": "http://localhost:5173"}
        )
        assert "X-Total-Count" in list_response.headers["access-control-expose-headers"]


def test_unexpected_error_is_logged_and_returns_safe_json(
    tmp_path, monkeypatch, caplog
):
    def fail_to_list_tasks(*args, **kwargs):
        raise RuntimeError("sensitive internal detail")

    monkeypatch.setattr("app.main.services.list_tasks", fail_to_list_tasks)
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app, raise_server_exceptions=False) as client, caplog.at_level(
        logging.ERROR
    ):
        client.post(
            "/api/auth/register",
            json={
                "name": "Тест",
                "email": "failure@example.com",
                "password": "test-password",
            },
        )
        token = client.post(
            "/api/auth/login",
            json={"email": "failure@example.com", "password": "test-password"},
        ).json()["access_token"]
        response = client.get(
            "/api/tasks",
            headers={
                "Origin": "http://localhost:5173",
                "Authorization": f"Bearer {token}",
            },
        )

    assert response.status_code == 500
    assert response.json() == {"detail": "Внутренняя ошибка сервера."}
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "sensitive internal detail" in caplog.text
    assert "Traceback (most recent call last)" in caplog.text
