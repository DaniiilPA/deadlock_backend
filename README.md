# Сервис мониторинга строительных площадок — «Аргус — СМР» (Backend)

Бэкенд-сервис и фоновый воркер видеоаналитики для автоматизированного контроля за объектами капитального строительства. Система сопоставляет видеопотоки со стройплощадок с утвержденным календарным планом, контролирует фактическое наличие техники на текущем этапе, фиксирует простои и выявляет регламентные отклонения.

---

## Ссылки на компоненты проекта

* **Репозиторий фронтенда:** [fruit-react](https://github.com/Finolop/fruit-react)
* **Веса модели детекции (`best.pt`):** [скачать с Google Drive](https://drive.google.com/file/d/1zkTY8rBt8bKqlXJAaDVzHwDzpZ5np2dp/view?usp=sharing)
* **Документация:** [Google Docs](https://docs.google.com/document/d/1FuQSR0WItCa34jEABzHTD657Uw9_gnBfRpuuE7bnzmg/edit?tab=t.0)
* **Презентация:** [Google Drive](https://drive.google.com/file/d/1obbHynODKZnOoBgMXJkox6DaHgzxYxGu/view)

---

## Стек технологий

* **Язык разработки:** Python 3.11+
* **Web-фреймворк:** FastAPI, Uvicorn
* **База данных:** PostgreSQL 16
* **ORM и миграции:** SQLAlchemy 2.0 (asyncio + asyncpg), Alembic
* **ML / Computer Vision:** PyTorch, Torchvision (MobileNetV3 ReID), Ultralytics (YOLO)
* **Фоновые процессы:** APScheduler, Asyncio (запускаются в контейнере `worker`)
* **Тестирование и линтинг:** `pytest`, `pytest-asyncio`, `pytest-cov`, `httpx`, `ruff`
* **Контейнеризация:** Docker, Docker Compose

---

## Архитектура контейнеров

В конфигурации `docker-compose.yml` развернуты 4 сервиса:

| Контейнер | Назначение | Порт |
| :--- | :--- | :--- |
| `app` | REST API сервис (бизнес-логика, графики, инциденты, `GET /health`) | 8000 |
| `worker` | Видеоаналитика (`vision` + `analytics`) и планировщик `APScheduler` (эскалации, синхронизация этапов, очистка кадров и устаревших `refresh_tokens`) | — |
| `postgres` | База данных PostgreSQL 16 | 5432 |
| `mock_camera` | Лёгкий эмулятор камеры (`Dockerfile.mock`, циклическая отдача тестовых кадров) | 8081 |

> Планировщик `APScheduler` живёт строго в `worker` (`app/tasks/pipeline.py`), поэтому API (`app`) можно безопасно масштабировать через `uvicorn --workers N` без дублирования фоновых задач.

---

## Внутренняя архитектура и ключевые решения

```mermaid
flowchart LR
    UI["fruit-react / HTTP Client"] --> API["API Layer (app/api)"]
    API --> SVC["Services (app/services)"]
    SVC --> REPO["Repositories (app/repositories)"]
    REPO --> DB[("PostgreSQL 16")]
    SVC --> CORE["Pure Domain & CV Core (app/core)"]
    WORKER["Worker (app/tasks: vision + analytics + APScheduler)"] --> SVC
    WORKER --> REPO
    WORKER --> ML["ML Pipeline (YOLO + MobileNetV3 ReID)"]
    WORKER --> CORE
```

- **Строгая слоистость (проверяется AST-тестами):** однонаправленные зависимости (`api → services → repositories → models`), чистый `app/core` без импортов `fastapi` и API-схем, единый формат ошибок `AppException` и типизированные JSONB-контракты (`DetectionItem`, `EmbeddingItem`, `EquipmentSummary`, `AlertDetails`).
- **Видеоаналитика и логика светофора:** пошаговый трекинг техники с защитой от мерцания YOLO (`app/core/vision_tracking.py`), кросс-камерная 1-to-1 ReID-дедупликация, 5 категорий нарушений (`app/core/site_compliance.py`), светофор `GREEN → YELLOW → RED` («вечно жёлтые» правила для избытка и вспомогательной техники), ночной `RED WORK_OFF_SCHEDULE`, спецстатусы `PURPLE`/`ORANGE` и пининг кадров-улик.
- **Целостность БД и конкурентность:** единый порядок row-level блокировок (`Project FOR UPDATE → Alert / SpecialStatusWindow`), partial unique индексы (`uq_open_alert_per_project`, `uq_active_special_window_per_project`), `passive_deletes=True` с удалением JPEG при удалении камер и защита от висячих `frame_id`.
- **Безопасность:** анти-LFI/SSRF при загрузке кадров (`app/core/url_safety.py`: DNS pinning, allowlist хостов, `follow_redirects=False`, проверка magic bytes), проверка владения ресурсом от IDOR, мгновенный отзыв прав при понижении роли, защита последнего `admin`, HttpOnly refresh-cookie с ротацией сессий.
- **Тестирование и защита контрактов:** 191 unit + integration тест на изолированной `app_db_test` (`SAVEPOINT` rollback), OpenAPI-тест совместимости всех 34 живых ручек `fruit-react` и AST-тесты чистоты слоёв.

---

## Быстрый старт (Docker Compose)

### 1. Подготовка окружения

Скопируйте `.env.example` в `.env` и задайте сильный `JWT_SECRET_KEY` (минимум 32 символа, отличный от плейсхолдера):

```bash
cp .env.example .env
```

Основные переменные окружения описаны в `.env.example` (`DATABASE_URL`, `TEST_DATABASE_URL`, `JWT_SECRET_KEY`, `CORS_ORIGINS`, `ALLOWED_INTERNAL_CAMERA_HOSTS`, настройки cookie и т.д.). В `docker-compose.yml` для локального HTTP-демо по умолчанию выставлен `COOKIE_SECURE=false` (для HTTPS/прода задайте `COOKIE_SECURE=true`).

### 2. Веса модели (`best.pt`)

Поместите файл весов `best.pt` в корень `BackendHack/`. По умолчанию используется безопасный режим `ALLOW_MOCK_ML=false` (без файла весов обработка кадров отклоняется); для локального демо без весов включите симулятор явно через `ALLOW_MOCK_ML=true` в `.env`.

### 3. Сборка и запуск контейнеров

```bash
docker compose up -d --build
```

При старте `app` автоматически применяет миграции `alembic upgrade head` и идемпотентный сид `python seed_db.py`, после чего поднимает API и проходит healthcheck `GET /health`.

---

## Доступ к сервисам

* **Healthcheck API и БД:** http://localhost:8000/health
* **Swagger UI основного API:** http://localhost:8000/docs
* **Эмулятор камеры (кадр):** http://localhost:8081/frame.jpg
* **Swagger UI эмулятора:** http://localhost:8081/docs

---

## Тестовые учетные записи

Скрипт `seed_db.py` идемпотентно создает справочники, шаблоны этапов из `стройка.csv` и базовые учетные записи:

| Роль | Email | Пароль | Полномочия |
| :--- | :--- | :--- | :--- |
| `Администратор (Департамент)` | `admin@build.ru` | `admin12345` | Создание ОКС, назначение команды, выдача ролей, системные настройки, конфиг воркера |
| `Инженер технадзора` | `engineer@build.ru` | `engineer123` | Реакция на `RED`-алерты, спецстатусы `PURPLE`/`ORANGE`, отчёты разбора, каскадный сдвиг, досрочное завершение этапов, настройки ОКС |
| `Прораб` | `foreman@build.ru` | `foreman123` | Редактирование плана в `DRAFT`, утверждение графика, ручной старт этапов, контроль `YELLOW`-алертов |

---

## Работа с эмулятором камеры (`MockServer`)

Исходные файлы кадров помещаются в директорию `MockServer/dataset/` (`.png`, `.jpg`, `.jpeg`). Сервис отдает их по кругу.

При привязке камеры к объекту (`POST /api/v1/projects/{project_id}/cameras`) указывается внутренний адрес Docker-сети (хост `mock_camera` разрешён через `ALLOWED_INTERNAL_CAMERA_HOSTS`):

```text
http://mock_camera:8081/frame.jpg
```

---

## Локальная разработка, миграции и тесты

### Установка зависимостей

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r requirements-dev.txt
```

### Изолированная тестовая БД (`app_db_test`)

Интеграционные тесты используют отдельную БД с суффиксом `_test` (см. `TEST_DATABASE_URL` в `.env.example`), накатывают миграции один раз на сессию и изолируют каждый тест через внешний `rollback()` + `SAVEPOINT`:

```bash
docker compose up -d postgres
docker compose exec postgres psql -U postgres -d app_db -c "CREATE DATABASE app_db_test;"
```

### Запуск тестов и линтера

```bash
# Только быстрые unit-тесты (без PostgreSQL и best.pt)
pytest tests/unit -q

# Полный прогон unit + integration с отчётом покрытия
pytest --cov=app --cov-report=term-missing

# Проверка линтера ruff
ruff check app tests seed_db.py
```

### Миграции Alembic

```bash
# Создание миграции на изолированной тестовой БД (PowerShell)
$env:ALEMBIC_DATABASE_URL = "postgresql+asyncpg://postgres:postgrespassword@localhost:5432/app_db_test"
alembic revision --autogenerate -m "describe_change"

# Проверка обратимости (upgrade -> downgrade -> upgrade)
alembic upgrade head
alembic downgrade -1
alembic upgrade head
```

---

## Полезные команды Docker

```bash
# Остановка контейнеров
docker compose down

# Остановка с полной очисткой тома PostgreSQL
docker compose down -v

# Просмотр логов сервиса (app / worker / mock_camera / postgres)
docker compose logs -f worker

# Перезапуск эмулятора камеры (сброс очереди кадров к первому)
docker compose restart mock_camera
```
