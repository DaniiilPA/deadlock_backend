---
name: backend-verify
description: >-
  Use this skill when verifying changes in BackendHack: checking Pydantic/SQLAlchemy
  contracts, Alembic migrations, CSV/YOLO class consistency, and running pytest or
  Docker smoke tests.
---

# Backend Verification Runbook (`BackendHack`)

Пошаговая проверка работоспособности бэкенда после внесения изменений. Все Python-команды выполнять через `BackendHack\.venv\Scripts\python.exe`.

## Шаги

1. **Проверка синтаксиса и импортов (быстрая, без Docker):**
   - `.\BackendHack\.venv\Scripts\python.exe -m compileall -q .\BackendHack\app`
2. **Сверка контрактов API ↔ Worker ↔ Frontend (Contract Guard):**
   - При изменении `app/schemas/` или `app/api/` проверь соответствующие вызовы и типы в `fruit-react/src/api/rtkApi.ts` (34 живые ручки не должны ломаться).
   - При изменении `JSONB`-полей (`detection_result`, `embeddings_data`, `equipment_summary`, `alerts.details`) сверь формат записи в `app/tasks/` с Pydantic-схемами.
3. **Проверка миграций и сидирования (если трогали модели или `стройка.csv`):**
   - Убедись, что создана миграция Alembic в `alembic/versions/`.
   - Проверь обратимость на тестовой БД `app_db_test`: `alembic upgrade head` → `alembic downgrade -1` → `alembic upgrade head`.
   - Проверь, что `seed_db.py` идемпотентен и все коды техники из `стройка.csv` присутствуют в `equipment_types`.
4. **Запуск тестов (`pytest`):**
   - Unit-тесты (без БД): `.\BackendHack\.venv\Scripts\python.exe -m pytest tests/unit`
   - Полный прогон (с Docker PostgreSQL `app_db_test`): `.\BackendHack\.venv\Scripts\python.exe -m pytest`
   - Для сквозной smoke-проверки через Docker Compose:
     - `docker compose up -d --build`
     - `docker compose exec app alembic upgrade head`
5. **Проверка чистоты Git:**
   - Выполни `git -C BackendHack status --short` и убедись, что `.env`, `best.pt`, `storage/` и временные файлы не попали в индекс.
