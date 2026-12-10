import logging
import os
import tempfile
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Any, Iterator, Literal

from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy.engine import Connection, Engine

from app import auth, services

TaskStatus = Literal["planned", "in_progress", "done"]
TaskSort = Literal["created_at", "updated_at", "due_date", "title"]
PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = PROJECT_ROOT / "static"
logger = logging.getLogger(__name__)


class TaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    due_date: date | None = None
    status: TaskStatus = "planned"


class TaskUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    due_date: date | None = None
    status: TaskStatus | None = None


class TaskReplace(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    due_date: date | None = None
    status: TaskStatus = "planned"


class TaskRead(BaseModel):
    id: int
    title: str
    description: str
    due_date: date | None
    status: TaskStatus
    study_seconds: int = 0
    created_at: datetime
    updated_at: datetime


class TaskFocus(BaseModel):
    task: TaskRead
    reason: str


StudySessionStatus = Literal["running", "paused", "completed"]


class StudySessionStart(BaseModel):
    task_id: int | None = None


class StudySessionRead(BaseModel):
    id: int
    task_id: int | None
    task_title: str | None
    status: StudySessionStatus
    started_at: datetime
    accumulated_seconds: int
    last_resumed_at: datetime | None
    ended_at: datetime | None
    elapsed_seconds: int


class StudyTodayRead(BaseModel):
    date: date
    seconds: int


def create_app(database_path: str | None = None) -> FastAPI:
    resolved_database_path = (
        database_path
        or os.getenv("DATABASE_URL")
        or os.getenv("DATABASE_PATH", str(PROJECT_ROOT / "data" / "tasks.db"))
    )
    temporary_database_directory = None
    if resolved_database_path == ":memory:":
        temporary_database_directory = tempfile.TemporaryDirectory(
            prefix="study-planner-"
        )
        resolved_database_path = str(
            Path(temporary_database_directory.name) / "tasks.db"
        )
    engine: Engine = services.create_database_engine(resolved_database_path)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            auth.validate_secret_key()
            services.initialize_database(engine)
            yield
        finally:
            engine.dispose()
            if temporary_database_directory is not None:
                temporary_database_directory.cleanup()

    application = FastAPI(
        title="Учебный планер API",
        description="API для задач и учёта времени учебных сессий.",
        version="1.1.0",
        lifespan=lifespan,
        openapi_tags=[
            {
                "name": "Аутентификация",
                "description": "Регистрация и JWT-авторизация пользователей.",
            },
            {
                "name": "Задачи",
                "description": "Создание, поиск, изменение и удаление учебных задач.",
            },
            {
                "name": "Учебные сессии",
                "description": "Запуск, пауза, продолжение и завершение таймера учёбы.",
            },
        ],
    )
    cors_origins = [
        origin.strip()
        for origin in os.getenv(
            "CORS_ORIGINS",
            "http://localhost:3000,http://127.0.0.1:3000,"
            "http://localhost:5173,http://127.0.0.1:5173",
        ).split(",")
        if origin.strip()
    ]
    application.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Total-Count"],
    )
    application.state.database_engine = engine
    application.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @application.exception_handler(Exception)
    async def internal_error_handler(request: Request, exc: Exception):
        logger.error(
            "Unhandled error while handling %s %s",
            request.method,
            request.url.path,
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        origin = request.headers.get("origin")
        error_headers = {}
        if origin and (origin in cors_origins or "*" in cors_origins):
            error_headers["Access-Control-Allow-Origin"] = (
                "*" if "*" in cors_origins else origin
            )
            if "*" not in cors_origins:
                error_headers["Vary"] = "Origin"
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": "Внутренняя ошибка сервера."},
            headers=error_headers,
        )

    def database_dependency() -> Iterator[Connection]:
        with services.get_connection(engine) as connection:
            yield connection

    def authenticated_user(
        authorization: Annotated[str | None, Header()] = None,
        connection: Connection = Depends(database_dependency),
    ) -> dict[str, Any]:
        user = auth.get_current_user(connection, authorization)
        connection.rollback()
        return user

    @application.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC_DIR / "index.html")

    @application.post(
        "/api/auth/register",
        response_model=auth.UserRead,
        status_code=status.HTTP_201_CREATED,
        tags=["Аутентификация"],
        summary="Зарегистрировать пользователя",
        description="Создаёт пользователя с уникальным email и сохраняет bcrypt-хеш его пароля.",
    )
    @application.post("/api/register", include_in_schema=False)
    @application.post("/auth/register", include_in_schema=False)
    def register(
        payload: auth.RegisterRequest,
        connection: Connection = Depends(database_dependency),
    ):
        return auth.register_user(connection, payload)

    @application.post(
        "/api/auth/login",
        response_model=auth.TokenResponse,
        tags=["Аутентификация"],
        summary="Войти и получить токен",
        description="Проверяет email и пароль пользователя и возвращает JWT-токен на один час.",
    )
    @application.post(
        "/api/login", response_model=auth.TokenResponse, include_in_schema=False
    )
    @application.post(
        "/auth/login", response_model=auth.TokenResponse, include_in_schema=False
    )
    async def login(request: Request):
        if request.headers.get("content-type", "").startswith("application/json"):
            payload = auth.LoginRequest.model_validate(await request.json())
        else:
            form = await request.form()
            payload = auth.LoginRequest(
                email=form.get("email") or form.get("username"),
                password=str(form.get("password") or ""),
            )
        email = payload.email or payload.username
        if email is None:
            raise HTTPException(status_code=422, detail="Укажите email.")
        with services.get_connection(request.app.state.database_engine) as connection:
            user = auth.authenticate_user(connection, email, payload.password)
            if user is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Неверный email или пароль.",
                )
            return {
                "access_token": auth.create_access_token(user["id"]),
                "token_type": "bearer",
            }

    @application.get(
        "/api/auth/me",
        response_model=auth.UserRead,
        tags=["Аутентификация"],
        summary="Получить профиль пользователя",
        description="Возвращает данные пользователя по заголовку Authorization: Bearer <token>.",
    )
    @application.get("/api/me", response_model=auth.UserRead, include_in_schema=False)
    @application.get(
        "/api/users/me", response_model=auth.UserRead, include_in_schema=False
    )
    @application.get("/auth/me", response_model=auth.UserRead, include_in_schema=False)
    def auth_me(
        authorization: Annotated[str | None, Header()] = None,
        connection: Connection = Depends(database_dependency),
    ):
        return auth.get_current_user(connection, authorization)

    @application.get(
        "/api/tasks",
        response_model=list[TaskRead],
        tags=["Задачи"],
        summary="Получить список задач",
        description="Возвращает задачи с фильтрацией по статусу и поиску, пагинацией и сортировкой.",
    )
    def list_tasks(
        response: Response,
        connection: Connection = Depends(database_dependency),
        user: dict[str, Any] = Depends(authenticated_user),
        task_status: Annotated[TaskStatus | None, Query(alias="status")] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0)] = 0,
        sort_by: TaskSort = "created_at",
        order: Literal["asc", "desc"] = "desc",
        search: Annotated[str | None, Query(max_length=200)] = None,
    ):
        response.headers["X-Total-Count"] = str(
            services.count_tasks(connection, user["id"], task_status, search)
        )
        return services.list_tasks(
            connection,
            user["id"],
            task_status=task_status,
            limit=limit,
            offset=offset,
            sort_by=sort_by,
            order=order,
            search=search,
        )

    @application.post(
        "/api/tasks",
        response_model=TaskRead,
        status_code=status.HTTP_201_CREATED,
        tags=["Задачи"],
        summary="Создать задачу",
        description="Создаёт новую учебную задачу. Активных задач не может быть больше 50.",
    )
    def create_task(
        task: TaskCreate,
        connection: Connection = Depends(database_dependency),
        user: dict[str, Any] = Depends(authenticated_user),
    ):
        return services.create_task(connection, user["id"], task.model_dump())

    @application.get(
        "/api/tasks/focus",
        response_model=TaskFocus,
        tags=["Задачи"],
        summary="Получить задачу для фокуса",
        description="Выбирает активную задачу с ближайшим дедлайном и объясняет причину выбора.",
    )
    def study_focus(
        connection: Connection = Depends(database_dependency),
        user: dict[str, Any] = Depends(authenticated_user),
    ):
        return services.get_study_focus(connection, user["id"])

    @application.get(
        "/api/study-sessions/active",
        response_model=StudySessionRead | None,
        tags=["Учебные сессии"],
        summary="Получить текущую учебную сессию",
        description="Возвращает активную или приостановленную сессию текущего пользователя.",
    )
    def active_study_session(
        connection: Connection = Depends(database_dependency),
        user: dict[str, Any] = Depends(authenticated_user),
    ):
        return services.get_active_session(connection, user["id"])

    @application.get(
        "/api/study-sessions/today",
        response_model=StudyTodayRead,
        tags=["Учебные сессии"],
        summary="Получить время учёбы за локальный день",
        description="Считает закрытые отрезки сессий внутри границ дня из часового пояса браузера.",
    )
    def today_study_time(
        local_date: date,
        day_start: datetime,
        next_day_start: datetime,
        connection: Connection = Depends(database_dependency),
        user: dict[str, Any] = Depends(authenticated_user),
    ):
        return services.get_today_study_seconds(
            connection,
            user["id"],
            local_date,
            day_start,
            next_day_start,
        )

    @application.post(
        "/api/study-sessions",
        response_model=StudySessionRead,
        status_code=status.HTTP_201_CREATED,
        tags=["Учебные сессии"],
        summary="Запустить учебную сессию",
        description="Запускает сессию с задачей или без неё; у пользователя может быть только одна активная сессия.",
    )
    def start_study_session(
        payload: StudySessionStart,
        connection: Connection = Depends(database_dependency),
        user: dict[str, Any] = Depends(authenticated_user),
    ):
        return services.start_study_session(
            connection, user["id"], payload.task_id
        )

    @application.post(
        "/api/study-sessions/{session_id}/pause",
        response_model=StudySessionRead,
        tags=["Учебные сессии"],
        summary="Приостановить учебную сессию",
        description="Останавливает начисление времени и сохраняет завершённый отрезок занятия.",
    )
    def pause_study_session(
        session_id: int,
        connection: Connection = Depends(database_dependency),
        user: dict[str, Any] = Depends(authenticated_user),
    ):
        return services.pause_study_session(connection, user["id"], session_id)

    @application.post(
        "/api/study-sessions/{session_id}/resume",
        response_model=StudySessionRead,
        tags=["Учебные сессии"],
        summary="Продолжить учебную сессию",
        description="Возобновляет отсчёт ранее приостановленной сессии.",
    )
    def resume_study_session(
        session_id: int,
        connection: Connection = Depends(database_dependency),
        user: dict[str, Any] = Depends(authenticated_user),
    ):
        return services.resume_study_session(connection, user["id"], session_id)

    @application.post(
        "/api/study-sessions/{session_id}/complete",
        response_model=StudySessionRead,
        tags=["Учебные сессии"],
        summary="Завершить учебную сессию",
        description="Фиксирует итоговое время и начисляет его связанной задаче.",
    )
    def complete_study_session(
        session_id: int,
        connection: Connection = Depends(database_dependency),
        user: dict[str, Any] = Depends(authenticated_user),
    ):
        return services.complete_study_session(connection, user["id"], session_id)

    @application.get(
        "/api/tasks/{task_id}",
        response_model=TaskRead,
        tags=["Задачи"],
        summary="Получить задачу по ID",
        description="Возвращает одну учебную задачу или сообщение 404, если задача не найдена.",
    )
    def get_task(
        task_id: int,
        connection: Connection = Depends(database_dependency),
        user: dict[str, Any] = Depends(authenticated_user),
    ):
        return services.get_task(connection, user["id"], task_id)

    @application.put(
        "/api/tasks/{task_id}",
        response_model=TaskRead,
        tags=["Задачи"],
        summary="Полностью заменить задачу",
        description="Замена всех редактируемых полей задачи. Не переданные необязательные поля сбрасываются.",
    )
    def replace_task(
        task_id: int,
        task: TaskReplace,
        connection: Connection = Depends(database_dependency),
        user: dict[str, Any] = Depends(authenticated_user),
    ):
        return services.replace_task(
            connection, user["id"], task_id, task.model_dump()
        )

    @application.patch(
        "/api/tasks/{task_id}",
        response_model=TaskRead,
        tags=["Задачи"],
        summary="Изменить задачу частично",
        description="Обновляет только переданные поля задачи, сохраняя остальные значения.",
    )
    def update_task(
        task_id: int,
        task: TaskUpdate,
        connection: Connection = Depends(database_dependency),
        user: dict[str, Any] = Depends(authenticated_user),
    ):
        return services.update_task(
            connection, user["id"], task_id, task.model_dump(exclude_unset=True)
        )

    @application.delete(
        "/api/tasks/{task_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        tags=["Задачи"],
        summary="Удалить задачу",
        description="Удаляет задачу по идентификатору и возвращает статус 204 без тела ответа.",
    )
    def delete_task(
        task_id: int,
        connection: Connection = Depends(database_dependency),
        user: dict[str, Any] = Depends(authenticated_user),
    ):
        services.delete_task(connection, user["id"], task_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return application


app = create_app()
