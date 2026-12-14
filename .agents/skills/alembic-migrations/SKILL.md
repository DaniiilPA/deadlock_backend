---
name: alembic-migrations
description: >-
  Use this skill when creating, reviewing, or testing Alembic database migrations
  in BackendHack (PostgreSQL 16, async SQLAlchemy 2.0, constraints/indexes, and
  upgrade/downgrade round-trip checks on app_db_test).
---

# Alembic Migrations Runbook (`BackendHack`)

Порядок безопасной работы с миграциями PostgreSQL 16 в `BackendHack/alembic/`.

## 1. Главные правила
1. Любое изменение в `app/db/models/` (таблицы, колонки, типы, `FK`, `UNIQUE`, индексы) **обязательно** оформляется миграцией в `alembic/versions/`.
2. **Никогда не доверяй `autogenerate` вслепую:**
   - Проверь сгенерированный файл руками: Alembic иногда пропускает частичные индексы (`postgresql_where`), изменения `JSONB`/`Enum` или порядок `drop_index` / `drop_table`.
   - Убедись, что `downgrade()` реально симметричен `upgrade()` и не падает.
3. **Изоляция тестовых миграций:** `alembic/env.py` поддерживает переменную `ALEMBIC_DATABASE_URL` (высший приоритет), чтобы проверять миграции на `app_db_test`, не затрагивая рабочую `app_db`.

## 2. Создание миграции (из `BackendHack/`)
```powershell
$env:ALEMBIC_DATABASE_URL = "postgresql+asyncpg://postgres:postgrespassword@localhost:5432/app_db_test"
.\.venv\Scripts\python.exe -m alembic revision --autogenerate -m "short_descriptive_name"
```
После генерации прочитай новый файл в `alembic/versions/` и при необходимости допиши явные `op.create_index(..., postgresql_where=sa.text(...))` и `op.create_unique_constraint(...)`.

## 3. Обязательная проверка обратимости (на `app_db_test`)
Перед коммитом прогони полный цикл **вверх → вниз → вверх**:
```powershell
$env:ALEMBIC_DATABASE_URL = "postgresql+asyncpg://postgres:postgrespassword@localhost:5432/app_db_test"
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic downgrade -1
.\.venv\Scripts\python.exe -m alembic upgrade head
```
Если `downgrade -1` или повторный `upgrade head` падает — миграция не готова.

## 4. Частые грабли в PostgreSQL / SQLAlchemy 2.0
- Частичные уникальные индексы (`WHERE project_id IS NULL`) задаются через `sa.Index(..., unique=True, postgresql_where=sa.text("project_id IS NULL"))`.
- При добавлении `NOT NULL` колонки в уже существующую таблицу либо задавай `server_default`, либо заполняй данные перед `alter_column(..., nullable=False)`.
- Не редактируй уже применённые на `main` миграции (`07a2e33bc505`, `10e159511290`, `a1b2c3d4e5f6`) — создавай новую миграцию поверх `head`.
