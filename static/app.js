const taskForm = document.querySelector("#task-form");
const authScreen = document.querySelector("#auth-screen");
const appScreen = document.querySelector("#app-screen");
const authForm = document.querySelector("#auth-form");
const authTitle = document.querySelector("#auth-title");
const authNameField = document.querySelector("#auth-name-field");
const authSubmit = document.querySelector("#auth-submit");
const authError = document.querySelector("#auth-error");
const authToggle = document.querySelector("#auth-toggle");
const logoutButton = document.querySelector("#logout");
const taskList = document.querySelector("#task-list");
const statusFilter = document.querySelector("#status-filter");
const taskSearch = document.querySelector("#task-search");
const sortOrder = document.querySelector("#sort-order");
const taskCount = document.querySelector("#task-count");
const todayStudyTime = document.querySelector("#today-study-time");
const focusTab = document.querySelector("#focus-tab");
const tasksTab = document.querySelector("#tasks-tab");
const focusView = document.querySelector("#focus-view");
const tasksView = document.querySelector("#tasks-view");
const formError = document.querySelector("#form-error");
const pageError = document.querySelector("#page-error");
const studyFocus = document.querySelector("#study-focus");
const refreshFocus = document.querySelector("#refresh-focus");
const previousPage = document.querySelector("#previous-page");
const nextPage = document.querySelector("#next-page");
const pageIndicator = document.querySelector("#page-indicator");
const activeSessionPanel = document.querySelector("#active-session");
const sessionTaskTitle = document.querySelector("#session-task-title");
const sessionTaskDescription = document.querySelector("#session-task-description");
const sessionState = document.querySelector("#session-state");
const timerClock = document.querySelector("#timer-clock");
const sessionToggle = document.querySelector("#session-toggle");
const sessionComplete = document.querySelector("#session-complete");
const sessionMessage = document.querySelector("#session-message");
const startFreeSession = document.querySelector("#start-free-session");
const PAGE_SIZE = 20;
let taskOffset = 0;
let taskRequestSequence = 0;
let focusRequestSequence = 0;
let searchTimeout;
let registrationMode = false;
let currentFocus = null;
let activeSession = null;
let sessionDescriptionTaskId = null;
let sessionElapsedAtResponse = 0;
let sessionResponseTime = 0;
let timerInterval;

const statusLabels = {
  planned: "Запланирована",
  in_progress: "В работе",
  done: "Готово",
};

function showAuthScreen() {
  authScreen.hidden = false;
  appScreen.hidden = true;
  activeSession = null;
  currentFocus = null;
  studyFocus.replaceChildren();
  activeSessionPanel.hidden = true;
  sessionTaskDescription.textContent = "";
  sessionTaskDescription.hidden = true;
  sessionDescriptionTaskId = null;
  window.clearInterval(timerInterval);
}

function showAppScreen() {
  authScreen.hidden = true;
  appScreen.hidden = false;
}

function showView(view) {
  const focusIsVisible = view === "focus";
  focusView.hidden = !focusIsVisible;
  tasksView.hidden = focusIsVisible;
  focusTab.setAttribute("aria-pressed", String(focusIsVisible));
  tasksTab.setAttribute("aria-pressed", String(!focusIsVisible));
}

function setAuthMode(registering) {
  registrationMode = registering;
  authTitle.textContent = registering ? "Создать аккаунт" : "Вход";
  authNameField.hidden = !registering;
  authNameField.querySelector("input").required = registering;
  authSubmit.textContent = registering ? "Зарегистрироваться" : "Войти";
  authForm.elements.password.autocomplete = registering
    ? "new-password"
    : "current-password";
  authToggle.textContent = registering
    ? "Уже есть аккаунт? Войти"
    : "Создать аккаунт";
  showError(authError);
}

function formatClock(totalSeconds) {
  const seconds = Math.max(0, Math.floor(totalSeconds));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const remainder = seconds % 60;
  return [hours, minutes, remainder]
    .map((value) => String(value).padStart(2, "0"))
    .join(":");
}

function formatStudyDuration(totalSeconds) {
  if (totalSeconds > 0 && totalSeconds < 60) {
    return `${Math.floor(totalSeconds)} сек`;
  }
  const minutes = Math.floor(totalSeconds / 60);
  const hours = Math.floor(minutes / 60);
  const remainingMinutes = minutes % 60;
  if (hours === 0) return `${minutes} мин`;
  return remainingMinutes === 0
    ? `${hours} ч`
    : `${hours} ч ${remainingMinutes} мин`;
}

function showError(element, message = "") {
  element.textContent = message;
}

async function request(path, options = {}, onResponse = () => {}) {
  const token = localStorage.getItem("study-planner-token");
  const response = await fetch(path, {
    ...options,
    headers: {
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...(token && !path.startsWith("/api/auth/")
        ? { Authorization: `Bearer ${token}` }
        : {}),
      ...options.headers,
    },
  });
  if (!response.ok) {
    let payload = {};
    try {
      payload = await response.json();
    } catch {
      payload = {};
    }
    if (response.status === 401 && !path.startsWith("/api/auth/")) {
      localStorage.removeItem("study-planner-token");
      showAuthScreen();
    }
    const error = new Error(payload.detail || "Не удалось выполнить запрос.");
    error.status = response.status;
    throw error;
  }
  onResponse(response);
  return response.status === 204 ? null : response.json();
}

function renderStudyFocus(focus) {
  currentFocus = focus;
  if (activeSession?.task_id === focus.task.id) {
    studyFocus.replaceChildren();
    return;
  }

  const card = document.createElement("article");
  card.className = "focus-card";

  const title = document.createElement("h3");
  title.className = "task-title";
  title.textContent = focus.task.title;

  card.append(title);
  if (focus.task.description) {
    const description = document.createElement("p");
    description.className = "task-description";
    description.textContent = focus.task.description;
    card.append(description);
  }

  const details = document.createElement("p");
  details.className = "task-date";
  const dueDate = focus.task.due_date
    ? `Дедлайн: ${new Date(`${focus.task.due_date}T00:00:00`).toLocaleDateString("ru-RU")}`
    : "Без дедлайна";
  details.textContent = `${statusLabels[focus.task.status]} · ${dueDate}`;

  const reason = document.createElement("p");
  reason.className = "focus-reason";
  reason.textContent = focus.reason;

  const start = makeButton("Начать занятие", "button-primary", () =>
    startSession(focus.task.id),
  );
  start.disabled = Boolean(activeSession);
  start.dataset.startSession = "true";
  card.append(details, reason, start);
  studyFocus.replaceChildren(card);
}

async function loadSessionTaskDescription(session) {
  if (!session?.task_id) {
    sessionDescriptionTaskId = null;
    sessionTaskDescription.textContent = "";
    sessionTaskDescription.hidden = true;
    return;
  }
  if (sessionDescriptionTaskId === session.task_id) return;

  sessionDescriptionTaskId = session.task_id;
  sessionTaskDescription.textContent = "";
  sessionTaskDescription.hidden = true;
  try {
    const task = await request(`/api/tasks/${session.task_id}`);
    if (activeSession?.id !== session.id || !task.description) return;
    sessionTaskDescription.textContent = task.description;
    sessionTaskDescription.hidden = false;
  } catch (error) {
    if (activeSession?.id !== session.id) return;
    sessionDescriptionTaskId = null;
    showError(sessionMessage, error.message);
  }
}

function renderSessionClock() {
  if (!activeSession) return;
  const liveSeconds = activeSession.status === "running"
    ? Math.floor((Date.now() - sessionResponseTime) / 1000)
    : 0;
  timerClock.textContent = formatClock(sessionElapsedAtResponse + liveSeconds);
}

function renderActiveSession(session) {
  activeSession = session;
  showError(sessionMessage);
  if (!session) {
    if (currentFocus) renderStudyFocus(currentFocus);
    activeSessionPanel.hidden = true;
    sessionDescriptionTaskId = null;
    sessionTaskDescription.textContent = "";
    sessionTaskDescription.hidden = true;
    startFreeSession.disabled = false;
    document.querySelectorAll("[data-start-session]").forEach((button) => {
      button.disabled = button.dataset.taskDone === "true";
    });
    window.clearInterval(timerInterval);
    return;
  }

  activeSessionPanel.hidden = false;
  if (currentFocus?.task.id === session.task_id) {
    studyFocus.replaceChildren();
  }
  void loadSessionTaskDescription(session);
  startFreeSession.disabled = true;
  document.querySelectorAll("[data-start-session]").forEach((button) => {
    button.disabled = true;
  });
  sessionTaskTitle.textContent = session.task_title || "Занятие без задачи";
  sessionState.textContent = session.status === "paused"
    ? "На паузе"
    : "Сессия идёт";
  sessionToggle.textContent = session.status === "paused" ? "Продолжить" : "Пауза";
  sessionElapsedAtResponse = session.elapsed_seconds;
  sessionResponseTime = Date.now();
  renderSessionClock();
  window.clearInterval(timerInterval);
  if (session.status === "running") {
    timerInterval = window.setInterval(renderSessionClock, 1000);
  }
}

async function loadActiveSession() {
  const session = await request("/api/study-sessions/active");
  renderActiveSession(session);
}

async function loadTodayStudyTime() {
  const now = new Date();
  const startOfDay = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const nextDay = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1);
  const localDate = [
    now.getFullYear(),
    String(now.getMonth() + 1).padStart(2, "0"),
    String(now.getDate()).padStart(2, "0"),
  ].join("-");
  const params = new URLSearchParams({
    local_date: localDate,
    day_start: startOfDay.toISOString(),
    next_day_start: nextDay.toISOString(),
  });
  const totals = await request(`/api/study-sessions/today?${params}`);
  todayStudyTime.textContent = `Сегодня: ${formatStudyDuration(totals.seconds)}`;
}

async function startSession(taskId = null) {
  showError(pageError);
  try {
    const session = await request("/api/study-sessions", {
      method: "POST",
      body: JSON.stringify({ task_id: taskId }),
    });
    renderActiveSession(session);
    await Promise.all([loadTasks(), loadTodayStudyTime()]);
  } catch (error) {
    showError(pageError, error.message);
  }
}

async function toggleSession() {
  if (!activeSession) return;
  const action = activeSession.status === "paused" ? "resume" : "pause";
  try {
    const session = await request(
      `/api/study-sessions/${activeSession.id}/${action}`,
      { method: "POST" },
    );
    renderActiveSession(session);
    await loadTodayStudyTime();
  } catch (error) {
    showError(sessionMessage, error.message);
  }
}

async function completeSession() {
  if (!activeSession) return;
  try {
    await request(`/api/study-sessions/${activeSession.id}/complete`, {
      method: "POST",
    });
    renderActiveSession(null);
    await Promise.all([loadTasks(), loadTodayStudyTime()]);
    showError(pageError, "Занятие сохранено.");
  } catch (error) {
    showError(sessionMessage, error.message);
  }
}

async function loadStudyFocus() {
  const requestSequence = ++focusRequestSequence;
  studyFocus.replaceChildren();
  try {
    const focus = await request("/api/tasks/focus");
    if (requestSequence !== focusRequestSequence) return;
    renderStudyFocus(focus);
  } catch (error) {
    if (requestSequence !== focusRequestSequence) return;
    currentFocus = null;
    const message = error.status === 404
      ? "Пока нет активных задач. Добавь задачу, и здесь появится следующий шаг."
      : error.message;
    const empty = document.createElement("p");
    empty.className = error.status === 404 ? "empty-state" : "error";
    empty.textContent = message;
    studyFocus.replaceChildren(empty);
  }
}

function makeButton(label, className, onClick) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = `button ${className}`;
  button.textContent = label;
  button.addEventListener("click", onClick);
  return button;
}

function createEditForm(task, card) {
  const form = document.createElement("form");
  form.className = "edit-form";
  const title = document.createElement("input");
  title.name = "title";
  title.maxLength = 200;
  title.required = true;
  title.value = task.title;
  title.setAttribute("aria-label", "Название задачи");

  const description = document.createElement("textarea");
  description.name = "description";
  description.maxLength = 2000;
  description.rows = 2;
  description.value = task.description;
  description.setAttribute("aria-label", "Описание задачи");

  const dueDate = document.createElement("input");
  dueDate.name = "due_date";
  dueDate.type = "date";
  dueDate.value = task.due_date || "";
  dueDate.setAttribute("aria-label", "Дедлайн");

  const actions = document.createElement("div");
  actions.className = "task-actions";
  actions.append(
    makeButton("Сохранить", "button-primary", () => form.requestSubmit()),
    makeButton("Отмена", "button-secondary", () => card.replaceChildren(...card.originalNodes)),
  );

  form.append(title, description, dueDate, actions);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      const data = new FormData(form);
      await request(`/api/tasks/${task.id}`, {
        method: "PATCH",
        body: JSON.stringify({
          title: data.get("title"),
          description: data.get("description"),
          due_date: data.get("due_date") || null,
        }),
      });
      await loadTasks();
    } catch (error) {
      showError(pageError, error.message);
    }
  });
  return form;
}

function renderTask(task) {
  const card = document.createElement("article");
  card.className = "task-card";

  const top = document.createElement("div");
  top.className = "task-top";
  const title = document.createElement("h3");
  title.className = "task-title";
  title.textContent = task.title;
  const statusText = document.createElement("span");
  statusText.className = "eyebrow";
  statusText.textContent = statusLabels[task.status];
  top.append(title, statusText);
  card.append(top);

  if (task.description) {
    const descriptionDetails = document.createElement("details");
    descriptionDetails.className = "task-description-details";
    const descriptionSummary = document.createElement("summary");
    descriptionSummary.textContent = "Показать описание";
    descriptionDetails.addEventListener("toggle", () => {
      descriptionSummary.textContent = descriptionDetails.open
        ? "Скрыть описание"
        : "Показать описание";
    });
    const description = document.createElement("p");
    description.className = "task-description";
    description.textContent = task.description;
    descriptionDetails.append(descriptionSummary, description);
    card.append(descriptionDetails);
  }

  if (task.due_date) {
    const dueDate = document.createElement("p");
    dueDate.className = "task-date";
    dueDate.textContent = `Дедлайн: ${new Date(`${task.due_date}T00:00:00`).toLocaleDateString("ru-RU")}`;
    card.append(dueDate);
  }

  if (task.study_seconds > 0) {
    const timeSpent = document.createElement("p");
    timeSpent.className = "task-date";
    timeSpent.textContent = `Занимался: ${formatStudyDuration(task.study_seconds)}`;
    card.append(timeSpent);
  }

  const actions = document.createElement("div");
  actions.className = "task-actions";
  const status = document.createElement("select");
  status.setAttribute("aria-label", `Статус задачи «${task.title}»`);
  Object.entries(statusLabels).forEach(([value, label]) => {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = label;
    option.selected = value === task.status;
    status.append(option);
  });
  status.addEventListener("change", async () => {
    try {
      await request(`/api/tasks/${task.id}`, {
        method: "PATCH",
        body: JSON.stringify({ status: status.value }),
      });
      await loadTasks();
    } catch (error) {
      showError(pageError, error.message);
    }
  });
  const startTimerButton = makeButton("Начать занятие", "button-primary", () =>
    startSession(task.id),
  );
  startTimerButton.disabled = Boolean(activeSession);
  startTimerButton.dataset.startSession = "true";
  startTimerButton.dataset.taskDone = String(task.status === "done");
  actions.append(
    startTimerButton,
    status,
    makeButton("Изменить", "button-secondary", () => {
      card.originalNodes = Array.from(card.childNodes);
      card.replaceChildren(createEditForm(task, card));
    }),
    makeButton("Удалить", "button-danger", async () => {
      if (!window.confirm(`Удалить задачу «${task.title}»?`)) return;
      try {
        await request(`/api/tasks/${task.id}`, { method: "DELETE" });
        await loadTasks();
      } catch (error) {
        showError(pageError, error.message);
      }
    }),
  );
  card.append(actions);
  return card;
}

async function loadTasks() {
  const requestSequence = ++taskRequestSequence;
  showError(pageError);
  const [sortBy, order] = sortOrder.value.split(":");
  const params = new URLSearchParams({
    limit: String(PAGE_SIZE),
    offset: String(taskOffset),
    sort_by: sortBy,
    order,
  });
  if (statusFilter.value) params.set("status", statusFilter.value);
  if (taskSearch.value.trim()) params.set("search", taskSearch.value.trim());
  try {
    let totalTasks = 0;
    const tasks = await request(
      `/api/tasks?${params}`,
      {},
      (response) => {
        totalTasks = Number(response.headers.get("X-Total-Count") || 0);
      },
    );
    if (requestSequence !== taskRequestSequence) return;
    if (tasks.length === 0 && taskOffset > 0) {
      const lastPageOffset = totalTasks === 0
        ? 0
        : Math.floor((totalTasks - 1) / PAGE_SIZE) * PAGE_SIZE;
      if (lastPageOffset !== taskOffset) {
        taskOffset = lastPageOffset;
        return loadTasks();
      }
    }
    await loadStudyFocus();
    if (requestSequence !== taskRequestSequence) return;
    taskList.replaceChildren();
    taskCount.textContent = `${totalTasks} ${totalTasks === 1 ? "задача" : "задач"}`;
    const currentPage = Math.floor(taskOffset / PAGE_SIZE) + 1;
    pageIndicator.textContent = `Страница ${currentPage}`;
    previousPage.disabled = taskOffset === 0;
    nextPage.disabled = taskOffset + tasks.length >= totalTasks;
    if (tasks.length === 0) {
      const empty = document.createElement("p");
      empty.className = "empty-state";
      empty.textContent = taskOffset > 0
        ? "На этой странице задач нет."
        : "Подходящих задач нет. Измени поиск или добавь задачу.";
      taskList.append(empty);
      return;
    }
    tasks.forEach((task) => taskList.append(renderTask(task)));
  } catch (error) {
    if (requestSequence !== taskRequestSequence) return;
    showError(pageError, error.message);
  }
}

taskForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  showError(formError);
  const data = new FormData(taskForm);
  try {
    await request("/api/tasks", {
      method: "POST",
      body: JSON.stringify({
        title: data.get("title"),
        description: data.get("description"),
        due_date: data.get("due_date") || null,
      }),
    });
    taskForm.reset();
    taskOffset = 0;
    await loadTasks();
  } catch (error) {
    showError(formError, error.message);
  }
});

statusFilter.addEventListener("change", () => {
  taskOffset = 0;
  loadTasks();
});
sortOrder.addEventListener("change", () => {
  taskOffset = 0;
  loadTasks();
});
taskSearch.addEventListener("input", () => {
  taskOffset = 0;
  taskRequestSequence++;
  window.clearTimeout(searchTimeout);
  searchTimeout = window.setTimeout(loadTasks, 200);
});
previousPage.addEventListener("click", () => {
  taskOffset = Math.max(0, taskOffset - PAGE_SIZE);
  loadTasks();
});
nextPage.addEventListener("click", () => {
  taskOffset += PAGE_SIZE;
  loadTasks();
});
refreshFocus.addEventListener("click", loadStudyFocus);
focusTab.addEventListener("click", () => showView("focus"));
tasksTab.addEventListener("click", () => showView("tasks"));
startFreeSession.addEventListener("click", () => startSession());
sessionToggle.addEventListener("click", toggleSession);
sessionComplete.addEventListener("click", completeSession);

authToggle.addEventListener("click", () => setAuthMode(!registrationMode));
authForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  showError(authError);
  const data = new FormData(authForm);
  const email = String(data.get("email") || "").trim();
  const password = String(data.get("password") || "");
  const credentials = { email, password };
  try {
    if (registrationMode) {
      await request("/api/auth/register", {
        method: "POST",
        body: JSON.stringify({
          ...credentials,
          name: String(data.get("name") || "").trim(),
        }),
      });
    }
    const tokenResponse = await request("/api/auth/login", {
      method: "POST",
      body: JSON.stringify(credentials),
    });
    localStorage.setItem("study-planner-token", tokenResponse.access_token);
    authForm.reset();
    showAppScreen();
    await initializeApp();
  } catch (error) {
    showError(authError, error.message);
  }
});

logoutButton.addEventListener("click", () => {
  localStorage.removeItem("study-planner-token");
  showAuthScreen();
  setAuthMode(false);
});

async function initializeApp() {
  showAppScreen();
  try {
    await Promise.all([
      loadActiveSession(),
      loadTodayStudyTime(),
      loadTasks(),
    ]);
  } catch (error) {
    showError(pageError, error.message);
  }
}

if (localStorage.getItem("study-planner-token")) {
  initializeApp();
} else {
  showAuthScreen();
  setAuthMode(false);
}
