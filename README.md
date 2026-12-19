# course-services

Учебный монорепозиторий платформы управления курсами, заданиями, сдачами, проверками, кэшированием и фоновой обработкой (лабораторные работы №1–8).

## Состав сервисов (Лабораторная №1)

| Каталог | Назначение |
|---|---|
| `course-service/` | Основной сервис курсов, записей студентов, заданий, сдач, оценок, вебхуков, Redis-кэша, Rate Limiter и Celery-задач |
| `plagiarism-service/` | Внешний сервис автоматической проверки работ на плагиат (интеграция по HTTP + HMAC-вебхуки) |
| `code-coordinator/` | Координатор исполнения и проверки кода (резерв под дальнейшее расширение) |
| `bff/` | Backend-for-Frontend для клиентских приложений (резерв под дальнейшее расширение) |

---

## Быстрый старт

### Вариант 1: Полный стек в Docker Compose (PostgreSQL + Redis + API + Celery Worker + Beat) — Лабораторная №8

Из корня репозитория:

```bash
cp -n .env.example .env
./ci.sh   # тесты (-m unit, покрытие >= 75%), линтеры (isort, black, mypy, ruff, pylint), сборка образа
./cd.sh   # поэтапный запуск: db+redis -> migrate -> course-service -> celery-worker+celery-beat
```

Или напрямую через `docker compose`:

```bash
cp -n .env.example .env
docker compose up -d --build
docker compose ps
```

Проверка:
- Healthcheck: `http://127.0.0.1:8000/service/` (`"database": "ok"`, `"cache": "redis_ok"`)
- Swagger UI: `http://127.0.0.1:8000/docs`
- OpenAPI JSON: `http://127.0.0.1:8000/openapi.json`
- E2E-сценарий: `cd course-service && uv run python ../scripts/e2e_demo.py`
- Остановка: `docker compose down` (с очисткой томов: `docker compose down -v`)

Все сервисы приложения (`migrate`, `course-service`, `celery-worker`, `celery-beat`) используют **один и тот же образ** `course-service/yagid:20261219` и **общий файл переменных окружения** `.env` (первые 4 строки — параметры PostgreSQL `POSTGRES_*`, с которыми совпадает `DATABASE_URL`), различаясь только `entrypoint`. В самих контейнерах приложения **нет bind-volume** (всё нужное копируется в `Dockerfile`, лишнее исключается через `.dockerignore`). С хоста доступен **только** `course-service` на порту `8000`; `db`, `redis`, `celery-worker` и `celery-beat` скрыты в общей bridge-сети `backend`.

### Вариант 2: Локальный запуск без Docker (SQLite + in-memory cache/Celery eager) — Лабораторная №1

```bash
cd course-service
cp .env.example .env
uv sync --group dev
uv run alembic upgrade head
uv run uvicorn src.main:app --host 127.0.0.1 --port 8888 --env-file .env --workers 1 --log-level info --no-access-log --log-config log-config.yaml
```

---

## Тесты, линтеры и миграции

```bash
cd course-service

# Юнит- и API-тесты с проверкой порога покрытия >= 75% (без Docker)
uv run pytest -v -m "not integration" --cov=src --cov-report=term-missing --cov-fail-under=75

# Интеграционные тесты на реальных PostgreSQL + Redis через testcontainers (требуется Docker)
uv run pytest -v -m integration

# Полный прогон всех тестов + покрытие
uv run pytest -v --cov=src --cov-report=term-missing --cov-fail-under=75

# Линтеры и строгая проверка типов
uv run ruff check ./src ./tests --config pyproject.toml
uv run mypy ./src --config-file pyproject.toml
uv run black --check ./src ./tests
uv run isort --check ./src ./tests
uv run radon cc src -s
uv run radon mi src -s

# Миграции Alembic (проверка переключения ревизий)
uv run alembic current
uv run alembic downgrade base
uv run alembic upgrade head
```

---

## Предметная область и контракт API (Лабораторные №2–3)

- Контракт OpenAPI YAML: [`course-service/openapi.yaml`](course-service/openapi.yaml)
- **Роли**:
  - `admin` — создаёт/удаляет курсы, назначает преподавателей, записывает/отчисляет студентов.
  - `teacher` (алиас `professor`) — редактирует только свои курсы (`professor_id`), управляет заданиями, выставляет финальную оценку и обратную связь (`Review`).
  - `student` — видит свои курсы (`PUBLISHED`, `COMPLETED`), отправляет решения на опубликованные задания (до `max_attempts`, по умолчанию 3), просматривает свои сдачи и оценки.
- **Идемпотентность**: все бизнес-`POST` требуют `Idempotency-Key` (UUID). Повтор с тем же телом → `200 OK`, повтор с другим телом → `409 Conflict` (`IDEMPOTENCY_KEY_REUSED`).
- **Аутентификация**: HS256 JWT (`Authorization: Bearer <token>`), различаются коды `TOKEN_MISSING`, `TOKEN_EXPIRED`, `TOKEN_INVALID`.
- **Ошибки и корреляция**: `application/problem+json` (`code`, `message`, `status`, `path`, `request_id`), сквозной `X-Request-ID` через `ContextVar`.

### Основные маршруты и HTTP-коды

| Метод | Адрес | Роли | Успешный код | Основные ошибки |
|---|---|---|---|---|
| `GET` | `/service/` | Все | `200` | — |
| `POST` | `/api/v1/courses` | `admin` | `201` / `200` (replay) | `401`, `403`, `409`, `422`, `429` |
| `GET` | `/api/v1/courses` | Все | `200` | `401`, `422`, `429` |
| `GET` | `/api/v1/courses/{course_id}` | По правам | `200` (`X-Cache`) | `401`, `404`, `429` |
| `PATCH` / `PUT` | `/api/v1/courses/{course_id}` | `admin`, владелец `teacher` | `200` | `401`, `403`, `404`, `409`, `429` |
| `DELETE` | `/api/v1/courses/{course_id}` | `admin` | `204` | `401`, `403`, `404`, `429` |
| `GET` | `/api/v1/courses/{course_id}/students` | По правам | `200` (`X-Cache`) | `401`, `404`, `429` |
| `POST` / `DELETE` | `/api/v1/courses/{course_id}/students/{student_id}` | `admin` | `201`/`200`, `204` | `401`, `403`, `404`, `409`, `429` |
| `GET` / `POST` | `/api/v1/courses/{course_id}/assignments` | По правам | `200`, `201`/`200` | `401`, `403`, `404`, `409`, `429` |
| `PATCH` / `PUT` / `DELETE` | `/api/v1/assignments/{assignment_id}` | `admin`, владелец `teacher` | `200`, `204` | `401`, `403`, `404`, `409`, `429` |
| `POST` | `/api/v1/submissions` | `student` (записан) | `201` / `200` (replay) | `401`, `403`, `404`, `409`, `429` |
| `GET` | `/api/v1/submissions/me` | `student` | `200` | `401`, `403`, `429` |
| `GET` | `/api/v1/submissions/{submission_id}` | По правам | `200` | `401`, `404`, `429` |
| `POST` | `/api/v1/submissions/{submission_id}/review` | `admin`, владелец `teacher` | `201` / `200` (replay) | `401`, `403`, `404`, `409`, `429` |
| `POST` | `/api/v1/webhooks/plagiarism` | HMAC-SHA256 | `202` | `401`, `404`, `422`, `429` |

---

## ADR — Архитектурное решение (Лабораторная №4)

- **Сравнение**: MVC/MVP/MVVM ориентированы на UI; классический Layered без инверсии зависимостей привязывает бизнес-логику к ORM/HTTP; **Hexagonal Architecture (Ports & Adapters)** разделяет домен/сценарии и инфраструктурные адаптеры.
- **Слои**:
  - `src/domain/`: доменные исключения (`errors.py`) и порты через `typing.Protocol` (`ports.py`: репозитории, `UnitOfWork`, `Checker`, `CachePort`, `RateLimiterPort`, `OutboxPublisher`, ACL DTO `CheckResult`).
  - `src/application/`: сценарии использования (`CourseService`, `SubmissionService`, `OutboxRelay`) и `idempotency.py` — тестируются изолированно без БД и Redis.
  - `src/infrastructure/`: адаптеры SQLAlchemy/Alembic (`db/`), HTTP ACL-клиент (`checker.py`), Redis/InMemory кэш и rate limiter (`cache.py`), Celery-приложение и задачи (`celery_app.py`, `tasks.py`).
  - `src/web/`: HTTP-адаптер FastAPI (`app.py`, `routers.py`, `schemas.py`, `auth.py`, `request_context.py`).
- **Паттерны**: Repository, Unit of Work, Transactional Outbox, Adapter / Anti-Corruption Layer (ACL), Null Object (`NoopChecker`, `NoopCacheAdapter`, `NoopRateLimiter`), Factory Method (`create_app`, `create_celery_app`).

---

## База данных, ER-диаграмма и устранение N+1 (Лабораторная №5)

- ER-диаграмма: [`course-service/docs/er-diagram.svg`](course-service/docs/er-diagram.svg)
- Базовый класс ORM: `class Base(AsyncAttrs, DeclarativeBase)`.
- Связи: `courses 1—N assignments`, `courses N—M students` (`course_enrollments`), `assignments 1—N submissions`, `submissions 1—0..1 reviews`.
- Оптимистичная блокировка: `Course.version_id` (`__mapper_args__ = {"version_id_col": version_id}`), трансляция `StaleDataError → ConflictError → HTTP 409`.
- **N+1**: в `SqlSubmissionRepository.list_for_student` используется `selectinload(Submission.review)` и `selectinload(Submission.assignment).selectinload(Assignment.course)`. Тест `test_list_submissions_prevents_n_plus_one_queries` через `sqlalchemy.event` подтверждает постоянное число `SELECT`-запросов (`<= 4` вместо `1 + 3*N`).

---

## Внешние интеграции и отказоустойчивость (Лабораторная №6)

- **Внешний HTTP-сервис**: `plagiarism-service` (`POST /checks`, входящий вебхук `POST /api/v1/webhooks/plagiarism`).
- **Паттерны отказоустойчивости (`HttpPlagiarismChecker`)**:
  - **Timeout**: `httpx.Timeout` + `asyncio.wait_for` (`CHECKER_TIMEOUT_SECONDS=2.0`).
  - **Retry**: экспоненциальный backoff на `429`, `5xx`, таймауты и обрывы потоков + `Idempotency-Key` (`CHECKER_MAX_ATTEMPTS=3`).
  - **Circuit Breaker**: `CLOSED → OPEN → HALF-OPEN` под `asyncio.Lock` (`CHECKER_FAILURE_THRESHOLD=3`, `CHECKER_RECOVERY_SECONDS=10.0`).
  - **Bulkhead**: `asyncio.Semaphore` + пул соединений (`CHECKER_MAX_CONCURRENCY=8`).
- **Защита вебхука**: HMAC-SHA256 подпись (`X-Webhook-Signature`), окно свежести (`X-Webhook-Timestamp`, `WEBHOOK_CLOCK_SKEW_SECONDS=300`), дедупликация по `event_id` в таблице `processed_webhooks`.

---

## Кэширование (Cache-Aside), Rate Limiting и Celery (Лабораторная №7)

### 1. Политика кэширования (Cache-Aside) и инвалидации
- **Что, когда и на какой срок кэшируем?**
  - `course:{course_id}` — JSON-представление `CourseRead` при первом чтении `GET /api/v1/courses/{course_id}`, TTL = `CACHE_COURSE_TTL_SECONDS` (`300` с).
  - `course:{course_id}:students` — список идентификаторов студентов курса при чтении курса/списка студентов, TTL = `CACHE_STUDENTS_TTL_SECONDS` (`120` с).
  - На каждом ответе выставляется диагностический заголовок `X-Cache: HIT | MISS | BYPASS`. При сбое Redis адаптер работает **fail-open** (логирует предупреждение и читает из БД). RBAC-проверки (`admin`, владелец `teacher`, записанный `student`) выполняются даже на cache HIT.
- **Когда и как инвалидируем?**
  - `PATCH`/`PUT /api/v1/courses/{id}` → удаление `course:{id}`.
  - `DELETE /api/v1/courses/{id}` → удаление `course:{id}` и `course:{id}:students`.
  - `POST`/`DELETE /api/v1/courses/{id}/students/{student_id}` → удаление `course:{id}:students`.
- **Сравнение с включённым и выключенным кэшированием** (проверяется тестом `test_cache_aside_hit_miss_invalidation_and_bypass_comparison`):

| Режим | 1-й `GET /courses/{id}` | 2-й `GET /courses/{id}` | После `PATCH /courses/{id}` |
|---|---|---|---|
| `CACHE_ENABLED=true` | `X-Cache: MISS` (≥ 1 SQL `SELECT`) | `X-Cache: HIT` (**0 SQL-запросов**) | `X-Cache: MISS` (инвалидация → свежие данные из БД) |
| `CACHE_ENABLED=false` | `X-Cache: BYPASS` (SQL `SELECT`) | `X-Cache: BYPASS` (SQL `SELECT`) | `X-Cache: BYPASS` (SQL `SELECT`) |

### 2. Rate Limiting
- Middleware `rate_limit_middleware` на `/api/v1/*` с атомарным Lua-скриптом в Redis (`INCR` + `EXPIRE` + `TTL`, фиксированное окно) и in-memory фоллбеком без Redis.
- Заголовки `X-RateLimit-Limit`, `X-RateLimit-Remaining`; при превышении — `429 Too Many Requests` (`application/problem+json`, `code: "RATE_LIMIT_EXCEEDED"`) + `Retry-After`.
- Параметры: `RATE_LIMIT_ENABLED`, `RATE_LIMIT_REQUESTS` (`60`), `RATE_LIMIT_WINDOW_SECONDS` (`60`).

### 3. Фоновые задачи Celery (`src/infrastructure/celery_app.py`, `src/infrastructure/tasks.py`)

| Задача | Назначение | Запуск и политика |
|---|---|---|
| `course_service.process_submission_check` | Отправка сдачи в `plagiarism-service` | По событию; `max_retries=3`, экспоненциальный backoff (`2^retries * backoff`), защита от дублей через `TaskDeduplicator` (`Redis SET NX EX`, освобождается при ошибке для ретрая) |
| `course_service.relay_outbox_events` | Публикация накопленных событий из `outbox_events` (Transactional Outbox) | Celery Beat каждые 30 с (`batch_size=50`) |
| `course_service.cleanup_expired_records` | Очистка устаревших записей `idempotency_records` и `processed_webhooks` | Celery Beat каждые 3600 с (`IDEMPOTENCY_RETENTION_HOURS=24`) |

Локально без Redis задачи проверяются в eager-режиме (`CELERY_TASK_ALWAYS_EAGER=true`, `broker=memory://`), а API выполняет проверку сдачи синхронно in-process. В Docker Compose брокер и бэкенд работают через Redis (`CELERY_BROKER_URL=redis://redis:6379/1`, `CELERY_RESULT_BACKEND=redis://redis:6379/2`, `CELERY_TASK_ALWAYS_EAGER=false`) — API автоматически отправляет задачу `process_submission_check` в брокер, откуда её забирает `celery-worker` с `task_acks_late=True` и `task_reject_on_worker_lost=True`.

---

## Контейнеризация, безопасность и CI (Лабораторная №8)

- **Многоступенчатый [`course-service/Dockerfile`](course-service/Dockerfile)**:
  - `builder` (`python:3.12-slim`) ставит зависимости через `uv sync --frozen --no-dev --no-install-project` с BuildKit cache mount.
  - `runtime` (`python:3.12-slim`) копирует только `.venv`, `src/`, `migrations/`, `alembic.ini`, `log-config.yaml`, `openapi.yaml` под непривилегированным пользователем `appuser` (`UID != 0`).
  - Секреты (`.env`, пароли, ключи), тесты и локальные БД исключены через [`course-service/.dockerignore`](course-service/.dockerignore).
- **Тег образа**: `course-service/yagid:20261219`.
- **Оркестрация [`docker-compose.yml`](docker-compose.yml)**: `db` (`postgres:16-alpine`), `redis` (`redis:7-alpine`), одноразовый `migrate` (`alembic upgrade head`), `course-service` (порт `8000:8000`), `celery-worker`, `celery-beat` в единой сети `backend`. С хоста доступен только `course-service`.
- **CI-конвейер [`.github/workflows/ci.yml`](.github/workflows/ci.yml)**: линтеры (`ruff`, `black`, `isort`, `mypy --strict`, `radon`), юнит-тесты с гейтом покрытия `>= 75%`, интеграционные тесты на `testcontainers` (PostgreSQL + Redis), сборка и проверка Docker-образа (непривилегированный пользователь и отсутствие `.env`/тестов).
