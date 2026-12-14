---
name: pytest-testing
description: >-
  Use this skill when writing, running, or debugging pytest unit and integration
  tests in BackendHack (async FastAPI, SQLAlchemy 2.0 SAVEPOINT isolation,
  app_db_test, fixtures, and regression tests).
---

# Pytest Testing Guide (`BackendHack`)

Стандарты написания и запуска тестов в `BackendHack`. Все команды запускаются строго через `BackendHack\.venv\Scripts\python.exe`.

## 1. Структура `tests/`
- `tests/conftest.py` — фикстуры тестовой БД (`app_db_test`), `db_session` (SAVEPOINT rollback), `test_app` (`create_app(check_db_on_startup=False)`), `client` (`AsyncClient` + `ASGITransport`), фабрики пользователей/токенов/проектов.
- `tests/unit/` — чистые быстрые тесты без БД, без сети и без `best.pt` (`alert_rules`, `utils`, `vision_analytics`, `url_safety`, валидация `стройка.csv`). Запускаются за <1 сек даже при выключенном Docker.
- `tests/integration/` — интеграционные тесты API/сервисов/репозиториев поверх реального PostgreSQL (`app_db_test`).

## 2. Изоляция БД (SAVEPOINT-паттерн)
- Интеграционные тесты используют **только** базу `app_db_test` (в `conftest.py` стоит жёсткий `assert`, что имя БД оканчивается на `_test`).
- В начале тестовой сессии на `app_db_test` один раз накатывается `alembic upgrade head`.
- Для каждого теста открывается внешняя транзакция на соединении (`NullPool`), а `AsyncSession` создаётся с `join_transaction_mode="create_savepoint"`. Любой `await session.commit()` внутри сервиса откатывается в конце теста внешним `await transaction.rollback()`.
- `test_app.dependency_overrides[get_db]` подменяет сессию во всех эндпоинтах.

## 3. Правила написания тестов
1. **Регрессионный тест на каждый багфикс/уязвимость:** тест обязан воспроизводить исходный баг (упасть на старом коде, пройти на исправленном).
2. **Честные проверки:** никогда не ослабляй `assert` ради зелёного прогона и не пропускай падающие тесты через `pytest.mark.skip`.
3. **Не мокай тестируемую логику:** для unit-тестов вызывай чистые функции напрямую; для integration-тестов ходи в реальный `AsyncClient` + `app_db_test` (мокать можно только внешнюю сеть / `ModelPipeline`).
4. **Чистая файловая система:** для тестов с кадрами/изображениями используй фикстуру `tmp_path` + `monkeypatch.setattr(settings, "STORAGE_DIR", str(tmp_path))`.

## 4. Команды запуска (PowerShell 5.1, из корня `hachathon/`)
- Только unit-тесты (без Docker):
  `.\BackendHack\.venv\Scripts\python.exe -m pytest BackendHack\tests\unit`
- Все тесты (требуется запущенный Docker Postgres с БД `app_db_test`):
  `.\BackendHack\.venv\Scripts\python.exe -m pytest BackendHack\tests`
- С отчётом покрытия:
  `.\BackendHack\.venv\Scripts\python.exe -m pytest BackendHack\tests --cov=app --cov-report=term-missing`
- Создание тестовой БД `app_db_test` в Docker (одноразово):
  `docker exec auth_postgres psql -U postgres -c "CREATE DATABASE app_db_test;"`
