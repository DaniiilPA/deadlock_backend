# PROGRESS.md — Трекер и база контекста `BackendHack` («Аргус — СМР»)

> **Назначение файла:** полная точка восстановления контекста после `/compact` или в новой сессии.
> **В начале сессии:** прочитай этот файл и `BackendHack/AGENTS.md` (а также `.agents/rules/architecture-first.md`).

---

## 1. Текущий статус

- **Активная зона разработки:** `BackendHack/` (только бэкенд; `fruit-react/` — только для сверки контрактов `src/api/rtkApi.ts`, не трогать без запроса).
- **Активная Git-ветка (`BackendHack`):** `dev` (рабочее дерево чистое после коммита Этапа 8; `main` не тронут на `b15fc10`).
- **Тестовое окружение:** Docker-контейнер `auth_postgres` запущен, БД `app_db_test` прогнана через `alembic upgrade head` (`237dd5b86c97`, round-trip `upgrade → downgrade → upgrade` проверен); `pytest` — **161/161 passed**, `ruff check app tests` — **0 ошибок по всему проекту**, `compileall=0`.
- **Последнее обновление:** 2026-12-14.
- **Текущая фаза:** **Этапы 0–8 завершены и подтверждены `APPROVE` от `code-reviewer`** (по итогам `post_hardening_production_audit.md` утверждены Этапы 7–9; Этап 10 — RTSP/ByteTrack — и фронт `fruit-react` осознанно исключены из текущего скоупа; на Этапе 8 закрыты критические баги бизнес-логики, транзакций, RBAC, валидации и индексов БД; **161/161 тестов зелёные**). Готовы переходить к финальному **Этапу 9** (продакшен-инфраструктура, 24/7 надёжность и SRE).
- **Локальная инфраструктура агента (единый источник в `BackendHack/.agents/`):**
  - `hachathon/AGENTS.md` и `BackendHack/AGENTS.md` (автоинклуд `@[...]` всех 3 правил из `BackendHack/.agents/rules/`, всегда в контексте)
  - `BackendHack/.agents/rules/`: `backend-core.md`, `architecture-first.md`, `code-review-gate.md`
  - `BackendHack/.agents/skills/`: `backend-verify/SKILL.md`, `context-handoff/SKILL.md`, `pytest-testing/SKILL.md`, `alembic-migrations/SKILL.md` (подключены в корне через `hachathon/.agents/skills.json`)
  - Субагент `code-reviewer` (строго read-only, вызывается перед коммитом каждого этапа по `code-review-gate.md`)
  - Файлы `AGENTS.md`, `PROGRESS.md` и `.agents/` отслеживаются в Git на ветке `dev` для бесшовного переноса контекста между устройствами.

---

## 2. Утверждённые архитектурные решения пользователя

1. **7 воркерных рудиментов → УДАЛИТЬ полностью** (воркер в том же монолите ходит в БД через общий Service-слой, а `test_all.py` заменится на `pytest`):
   - `POST /api/v1/alerts/trigger`
   - `POST /api/v1/alerts/check-escalations`
   - `POST /api/v1/cameras/{camera_id}/frames/upload`
   - `POST /api/v1/cameras/{camera_id}/frames`
   - `PATCH /api/v1/frames/{frame_id}/detection`
   - `POST /api/v1/monitoring/interval-analytics`
   - `GET /api/v1/projects/{project_id}/schedules/current-requirements`
2. **Неподключённые к UI продуктовые ручки (13 шт.):**
   - **УДАЛИТЬ (3 шт.):** `GET /api/v1/projects/{project_id}/frames`, `PATCH /api/v1/frames/{frame_id}/evidence`, `GET /api/v1/dictionaries/stage-templates`.
   - **ОСТАВИТЬ (10 шт.):** `GET /projects/{id}/audit-trail`, `GET /analytics/department-overview`, `GET /special-statuses/projects/{id}/orange-reports`, `PATCH /projects/{id}`, `POST /auth/logout-all`, `GET/PUT /projects/{id}/settings`, `GET/PUT /dictionaries/system-settings`, `GET /projects/{id}/interval-analytics` (+ `GET/PUT /monitoring/worker-config` строго для `admin`).
   - **Неприкосновенные живые ручки `fruit-react/src/api/rtkApi.ts` (34 шт.):** сохраняют URL и контракты (Auth: 7, Projects: 6, Dictionaries: 2, Schedules: 7, Alerts: 3, Special Statuses: 3, Monitoring: 5, Analytics: 1).
3. **`SystemSetting` и `worker_config.json`:**
   - Реально подключить `SystemSetting` (индивидуальные пороги ОКС + глобальный fallback) к `analytics.py` и `scheduler.py`.
   - Перенести runtime-параметры воркера из файла `worker_config.json` в PostgreSQL (таблица `worker_configs`), удалить `worker_config.json` из диска и git.
4. **Тестирование (`pytest`):**
   - Отдельная тестовая БД `app_db_test` в Docker PostgreSQL + `alembic upgrade head` + откат каждого теста через `SAVEPOINT` (`join_transaction_mode="create_savepoint"`).
   - Быстрые unit-тесты без БД (`tests/unit/`) + честные интеграционные тесты с Postgres (`tests/integration/`).

---

## 3. Полная сводка находок аудита (`full_project_audit.md`)

### 3.1. Проверка данных (`стройка.csv` ↔ `seed_db.py` ↔ `best.pt`)
- `стройка.csv` (116 строк, 9 типов ОКС) полностью валиден — нет неизвестных кодов техники и сломанных FK.
- `best.pt` содержит ровно 13 классов, 1-в-1 совпадающих с `equipment_types.code` (`dump_truck`, `excavator`, `road_roller`, `loader_crane`, `concrete_mixer`, `bulldozer`, `truck`, `mobile_crane`, `backhoe_loader`, `front_loader`, `skid_steer_loader`, `tower_crane`, `concrete_pump`).
- **Баг в `seed_db.py:128,133`:** `"truck"` указан в `ml_class_names` одновременно у `dump_truck` и `truck`. Из-за сортировки по имени в `monitoring_service.py:275-282` «Самосвал» перезаписывает «Грузовик / длинномер», и каждый `truck` на снимках подписывается как «Самосвал».
- **Баг рестарта в `seed_db.py:185-189`:** при каждом рестарте `app` удаляются и пересоздаются все `StageTemplate` с новыми UUID.

### 3.2. Безопасность (`BackendHack`)
- **[CRITICAL] LFI + SSRF (`app/tasks/vision.py:22-43` + `app/main.py:66`):** `stream_url="/app/.env"` копирует локальный файл в `storage/cam_...jpg`, а `/static` отдаёт его без авторизации; также возможны запросы к внутренним IP / metadata (`169.254.169.254`).
- **[CRITICAL] Открытые воркерные ручки (`alerts.py:67`, `monitoring.py:127-222`):** доступны любому юзеру с ролью `["user"]` (закрывается удалением рудиментов + `admin` на `worker-config`).
- **[HIGH] IDOR в `schedules.py:106-143` / `schedule_service.py:194-318`:** `start_stage_manually` и `complete_stage_early` не проверяют `schedule.project_id == project_id`.
- **[HIGH] Публичный `/static` без авторизации (`app/main.py:66`):** удалить, т.к. живой UI берёт кадры через авторизованный `/cameras/snapshots`.
- **[HIGH] Дефолтный `JWT_SECRET_KEY` в `config.py:10` и `DEBUG=True` в `.env`.**
- **[MEDIUM]:** неограниченные `limit`/`offset` (нет `Query(ge/le)`), нет валидации ролей (`roles: list[str]`), нет нормализации email и обработки `IntegrityError` при гонке регистрации, синхронный `bcrypt` в event loop, слепое доверие `X-Forwarded-For`, несогласованная проверка `creator_id` в `AlertService`/`MonitoringService`.

### 3.3. Контрактные и логические баги (`BackendHack`)
1. **`detection_result` / `embeddings_data`:** `vision.py`/`model.py` пишут `list[dict]`, а в `schemas/monitoring.py` указано `dict[str, Any]` (ввести явные `DetectionItem`/`EmbeddingItem`).
2. **Расчёт простоя (`analytics.py:107-118`):** `max_dist_in_window` меряется до *всех* машин того же класса на промежуточных кадрах → при ≥2 стоящих экскаваторах оба ошибочно считаются активными; `idle_pixel_threshold` игнорируется.
3. **Мульти-камеры (`analytics.py:391-411` ↔ `analytics_service.py:81-83`):** воркер пишет суммарный итог проекта с `camera_id=frames[-1].camera_id`, а `get_live_summary` суммирует по каждой камере → завышение техники в N раз при N камерах.
4. **Отсутствует маппинг `ml_class_names` → `equipment_types.code` в `analytics.py:236-265`.**
5. **Конечный автомат алертов:** `action_taken` — сырой `str` (опечатка вешает светофор в `RED` навсегда); `reconcile_violations` может молча понизить `RED` → `YELLOW`; повторный `orange-report` падает `500 IntegrityError`; гонка на `uq_open_alert_per_project`; `get_current_special_status` не проверяет существование проекта.
6. **Графики и аудит:** дубли полей в `StageSyncItem` (`schemas/schedules.py:47-51`); `start_stage_manually` и `complete_stage_early` не пишут `user_id` в `AuditTrail`; `confirm_schedule` не проверяет `DRAFT` и непустоту; расхождение формулы прогресса (`utils.py` vs `project_repo.py`); ручная переупаковка `AppException → HTTPException` в `schedules.py`.
7. **Мелочи и блокировка event loop:** `uvicorn.run("main:app")` в `main.py:127`; `now` в `vision.py:65` вне цикла камер; синхронный PIL/file I/O в `monitoring_service.py:311-314`; импорт-тайм `ml_pipeline = ModelPipeline()` в `vision.py:19`; заглушка `critical_contractors=[]`; мёртвый код `fix_model.py`, `test.png`, неиспользуемые схемы/методы.

### 3.4. База данных, миграции и инфраструктура
- **Недостающие constraints/indexes:** `UNIQUE(project_id, user_id)` на `project_assignments`; partial unique index на `system_settings WHERE project_id IS NULL`; индекс `(project_id, interval_end DESC)` на `camera_interval_analytics`; составной индекс `(project_id, captured_at DESC)` на `camera_frame_analyses`.
- **APScheduler в `app/main.py:34`:** при `--workers > 1` джобы дублируются → перенести в `worker` (`app/tasks/pipeline.py`) + добавить очистку протухших `refresh_tokens`.
- **Docker:** `mock_camera` собирается из тяжёлого PyTorch-образа → вынести в `Dockerfile.mock`; убрать неиспользуемый `DEMO_MODE=true`.

### 3.5. Заметки по фронтенду `fruit-react` (зафиксировано для памяти, НЕ правим пока фокус на бэке)
- `nginx.conf`: regex `location ~* \.(jpg|png...)$` перебивает `location /static/` (404 в Docker).
- `AlertDecisionModal.tsx:71`: ищет `criticalViolation?.is_critical_path`, а бэк кладёт в `v.details.is_critical_path` (плашка «КРИТИЧЕСКИЙ ПУТЬ» никогда не видна).
- `EngineerPage.tsx`: поллит `GET /alerts` каждые 5с впустую (`_alertsData`); при `isPlanCaughtUp=true` всё равно шлёт `time_lost_hours=8`.
- `RegistryList.tsx`: `RED` попадает в фильтр «Форс-мажор (Фиолетовый)», но в таблице рисуется как «Штрафной коридор».
- `ForemanObjectManager.tsx`: `isLocallyConfirmed` не сбрасывается при смене `project.id`; `isShifted` всегда `true` из-за `phantom_* = base_*`.
- `ForemanPage.tsx:381`: кнопка «Отметить ликвидацию простоя» — локальная заглушка.
- JWT access-токен лежит в `localStorage` в двух ключах; 3 контура рефреша; legacy `api/*.ts` и `FramesGallery.tsx` не используются.

---

## 4. Порядок выполнения (`A → B → C` Roadmap, 7 этапов в ветке `dev`)

- [x] **Этап 0 — Каркас `pytest`, скилы `pytest-testing`/`alembic-migrations` и Testability-рефакторинг:**
  `requirements-dev.txt`, `pyproject.toml`, `.env.example`, `.gitignore` (`.pytest_cache/`, `.coverage`, `htmlcov/`, `storage/*`), безопасный `alembic/env.py` (`ALEMBIC_DATABASE_URL`), `create_app()`, thread-safe lazy `get_ml_pipeline()`, `STORAGE_DIR`/`TEST_DATABASE_URL`/валидация `JWT_SECRET_KEY` в `config.py`, `tests/conftest.py` (`app_db_test` + `SAVEPOINT` + `https://test`), 21/21 unit-тест (`alert_rules`, `utils`, `стройка.csv`, `bootstrap`). *(Примечание: Docker Postgres был выключен, интеграционные тесты с `app_db_test` прогоним при первом старте Postgres на Этапе 2.)*
- [x] **Этап 1 — Зачистка мёртвых эндпоинтов, схем и мусора (56 → 46 ручек):**
  Удалены 7 воркерных + 3 лишних продуктовых ручки, 13 неиспользуемых схем, мёртвые методы сервисов/репозиториев, `UploadFile` из `MonitoringService`, `fix_model.py`, `test.png`; убрана переупаковка `AppException → HTTPException` в `schedules.py`; добавлены `test_openapi_contracts.py` (34 UI + 12 продуктовых = 46) и `test_db_smoke.py` на `app_db_test` (27/27 passed, `code-reviewer`: `APPROVE`).
- [x] **Этап 2 — Безопасность (P0/High/Medium) + 4 инженерных улучшения + `test_url_safety.py`, `test_auth.py`, `test_security.py`:**
  `app/core/url_safety.py` (запрет LFI/SSRF, CGNAT/6to4/Teredo/неканонических IPv4, `host:port` allowlist, DNS pinning против TOCTOU), потоковый `fetch_camera_frame` с `MAX_FRAME_BYTES` и `follow_redirects=False`, удаление `/static`, фикс IDOR в `schedules`, `admin`-доступ на `GET /monitoring/worker-config`, `Query(ge=1, le=200)` / `Query(ge=0)`, `Literal`-валидация, нормализация email + `IntegrityError → 409` + лимит 72 байт для `bcrypt` в `to_thread`, `TRUST_PROXY_HEADERS`, единый RBAC `creator_id`; добавлены `.gitattributes`, `ruff`, `CORS_ORIGINS` в конфиге (с запретом `"*"`), `GET /health` + `healthcheck` в `docker-compose.yml`; **87/87 passed**, все 9 замечаний `code-reviewer` (3 HIGH, 4 MEDIUM, 2 LOW) закрыты.
- [x] **Этап 3 — Критические баги API, алертов, графиков + `test_projects.py`, `test_schedules.py`, `test_alerts.py`:**
  `DetectionItem`/`EmbeddingItem` подключены в `app/ml/model.py`; убраны дубли полей в `StageSyncItem`; фикс `truck → Самосвал` и идемпотентный upsert `StageTemplate` в `seed_db.py`; фикс `reconcile_violations` (сохранение `RED` и `escalate_at`), `flag_modified` на JSONB `alert.details`, единый порядок `FOR UPDATE` (`Project → Alert`), валидация `target_deadline` до мутации, дубль `orange-report` → 409, `get_current_special_status` → 404; `confirm_schedule` (DRAFT + непустота), `user_id` в `AuditTrail`, вынос SQL из `ScheduleService` в `ScheduleRepository`, `refresh(project)` в `update_project`, синхронизация SQL-формулы прогресса в `project_repo.py` с `utils.py` (включая `COALESCE` до `LEAST`); **100/100 passed**, все 9 замечаний `code-reviewer` закрыты.
- [x] **Этап 4 — Рефакторинг ML/Analytics (Functional Core) + `test_vision_analytics.py`, `test_monitoring.py`:**
  Создан чистый `app/core/vision_analytics.py` (пошаговый 1-к-1 трекинг простоя для ≥2 машин с учётом `idle_pixel_threshold`, защита от двойного учёта быстрой и уехавшей техники, 1-к-1 кросс-камерный ReID, `math.isfinite`, маппинг `ml_class_names → code`, реконсиляция мульти-камер, оценка 5 типов нарушений); фикс мульти-камер (`camera_id=None` + `AnalyticsRepository.get_latest_project_interval`); по-проектная/по-камерная изоляция с `rollback()` и очисткой осиротевших JPEG в `analytics.py`/`vision.py`, per-camera `now`, уникальные имена файлов; вынос PIL/IO и удаления файлов в `asyncio.to_thread` в `MonitoringService`; **123/123 passed**, `ruff=0`, `code-reviewer`: `APPROVE` после re-review (закрыты 3 HIGH, 4 MEDIUM, 4 LOW).
- [x] **Этап 5 — `SystemSetting` в работе + перенос `worker_config` в БД + миграция Alembic:**
  Создана singleton-модель `WorkerConfig` (`worker_configs`, `CheckConstraint("id = 1")`), перенесена `WorkerRuntimeConfig` в `app/schemas/monitoring.py`, реализован атомарный `upsert_worker_config` и DB-backed `GET/PUT /monitoring/worker-config`, удалены `app/core/worker_config.py`, `worker_config.json` и мёртвое `CameraFrameAnalysis.image_url`; подключён `SystemSetting` (динамическое наследование global → per-project override + `Field(ge/le)` + `IntegrityError`-защита) в `analytics.py` (`yellow_to_red_timeout_hours` для всех YELLOW-нарушений + lookback `idle_threshold_minutes` по Варианту Б) и `scheduler.py`/`MonitoringService.cleanup_frames_by_policy` (`frame_retention_minutes` для сырых + per-project/global `frame_retention_days` для отчётных кадров); создана миграция `bf6f0db74cfd` (`worker_configs`, `uq_project_assignments_project_user`, `uq_system_settings_global`, два `DESC`-индекса с безопасной дедупликацией) и проверена полным циклом `upgrade → downgrade → upgrade`; добавлены тесты `test_settings_and_worker_config.py` + unit-тест; **129/129 passed**, `code-reviewer`: `APPROVE` (`937e3bc`).
- [x] **Этап 6 — `APScheduler` в `worker`, Docker-оптимизация и финальная зачистка:**
  Перенесён `APScheduler` из `app/main.py` в `app/tasks/pipeline.py` (с `try ... finally: stop_scheduler(); await engine.dispose()`), добавлена ежечасная джоба `cleanup_refresh_tokens_job` (`AuthService.cleanup_stale_refresh_tokens` / `RefreshTokenRepository.delete_expired_or_deactivated`, удаляющая истёкшие токены и токены деактивированных пользователей), создан лёгкий `Dockerfile.mock` (прошёл сборку и smoke-импорт), убраны `DEMO_MODE=true` и `test_all.py`, вычищены все предупреждения `ruff check app tests` по всему репозиторию (0 ошибок), обновлён `README.md`; **132/132 passed (77% coverage по `app/`)**, `code-reviewer`: `APPROVE` (`dbea697`).
- [x] **Этап 7 — Критические баги пайплайна + ночной `RED`-алерт + гибкий таймер простоя (`post_hardening_production_audit.md`):**
  Улики (`trigger_frame_id` + валидированные по `project_id` `evidence_frame_ids`) помечаются `is_saved_for_report=True` без перезаписи исходного кадра на повторных 6с тиках; `fetch_camera_frame` проверяет `Content-Type` и magic bytes (JPEG/PNG/WebP/BMP) + чистит partial writes; `ModelPipeline` бросает ошибки на битых кадрах и отсутствующих весах (`ALLOW_MOCK_ML=False`, `YOLO_MODEL_PATH`, `MAX_IMAGE_PIXELS`, 1x PIL decode, клампинг bbox, полный 8×8 grayscale фоллбэк); добавлен ночной **`RED WORK_OFF_SCHEDULE`** (`work_day_start_hour`/`work_day_end_hour`/`site_timezone` в `SystemSetting` с сохранением при 3-полевом `PUT`, сохранением дневных `YELLOW`-алертов ночью и разграничением `moving_by_class` для статической техники `tower_crane`/`mobile_crane`/`concrete_pump`); отключён ложный `EQUIPMENT_DEFICIT` на `PLANNED`; добавлен гибкий `min_idle_duration_sec` (дефолт 30с для демо, до 86400с для прода) + по-камерный `IdleDurationTracker`; миграция `d36a794611aa` проверена round-trip; **150/150 passed**, `code-reviewer`: `APPROVE` после обязательного re-review (`22a3334`).
- [x] **Этап 8 — Критические баги бизнес-логики, транзакций, RBAC и валидации:**
  Единый порядок блокировок `Project → SpecialStatusWindow/Alert` (`FOR UPDATE` + `populate_existing=True`), `flush()` перед заменой активного окна, валидация `target_deadline > now`, `ensure_utc` в `_parse_dt_safe`, изоляция по проектам в `check_and_escalate_alerts`/`check_and_expire_special_statuses`/`sync_all_active_projects_stages`, облегчён `AlertRepository.get_alert_by_id`; атомарный `cascade_shift` (`sync_stage_statuses(..., commit=False)` + `lock_project_status()` + синхронизация `phantom_*` + откат в `PLANNED`), починка `bulk_sync` (удаление убранных этапов, `allowed_equipment`, проверка FK/`base_end > base_start`/`sequence_order`), `ACTIVE`-guards + запрет рестарта `COMPLETED`/`DELAYED` + автопереход ОКС в `COMPLETED`; единый `app/core/permissions.py:has_project_access` (отзыв доступа у разжалованных `creator_id` и назначенных сотрудников), защита последнего админа (`LAST_ADMIN_PROTECTED`), реальное удаление cookie при 401 на `/auth/refresh` + динамический `settings.COOKIE_NAME`, запрет неактивного `ProjectType`, пагинация `/auth/users` и `/orange-reports`; фикс двойного учёта `PURPLE`/`ORANGE` в `department-overview`, off-by-one `days_current`, границы валидации (`_MAX_URL_LENGTH=1024`, `time_lost_hours`, `shift_days`, `VARCHAR(255)`, непустые комментарии); миграция `237dd5b86c97` проверена round-trip; **161/161 passed**, `code-reviewer`: `APPROVE` (0 CRITICAL/HIGH, закрыты все 3 MEDIUM и 3 LOW).
- [ ] **Этап 9 — Продакшен-инфраструктура, 24/7 надёжность и безопасность (SRE):**
  Параллельный опрос камер (`Semaphore` + `asyncio.wait_for` + circuit breaker + детекция «камера офлайн»), фикс `httpcore` SNI pooling и IPv4 fallback, батч-очистка файлов + удаление JPEG при `delete_camera` + retention на `camera_interval_analytics`, таймауты БД, rate-limiting (`/login`, `/register`, `/snapshots`) + кэш/ресайз снимков, раздельные Docker-образы (`app` без PyTorch, `worker` с весами, non-root, без `--reload`), `pg_advisory_lock` + флаг `SEED_DEMO_USERS`, абстракция `FrameStorage` (Local/S3), JSON-логи (фикс `[ANALYTICS]`), `/live` + `/ready`, worker healthcheck + `SIGTERM` + `misfire_grace_time=30`.

---

## 5. Лог выполненных шагов

- **2026-12-13:** Проведён полный аудит `BackendHack` + `fruit-react` (все 56 ручек, схемы, воркеры, `стройка.csv`, `best.pt`, миграции, `nginx.conf`, Docker).
- **2026-12-13:** Создана ветка `dev` в `BackendHack` от `main`, оформлены `AGENTS.md`, `.agents/rules/architecture-first.md`, `.agents/skills/`, `.gitignore`.
- **2026-12-14:** Согласованы решения (A1–A4), составлен `implementation_plan.md` на 7 этапов, всё зафиксировано в `BackendHack/PROGRESS.md` перед `/compact`.
- **2026-12-14:** Выполнен **Этап 0** на ветке `dev`: добавлены скилы `pytest-testing` и `alembic-migrations`, настроены `pyproject.toml`, `requirements-dev.txt`, `.env.example`, `.gitignore`, `alembic/env.py`, выполнен testability-рефакторинг (`config.py`, `main.py`, `vision.py`), создан `tests/conftest.py` и 21 unit-тест (21/21 passed). Пройдено ревью `code-reviewer` (исправлены 1 HIGH, 3 MEDIUM, 2 LOW).
- **2026-12-14:** Выполнен **Этап 1** на ветке `dev`: удалены 10 мёртвых ручек (56 → 46), 13 мёртвых схем, неиспользуемые методы в сервисах/репозиториях, `UploadFile` из `MonitoringService`, `fix_model.py`, `test.png`; убрана переупаковка `AppException → HTTPException` в `schedules.py`; поднята `app_db_test` в Docker Postgres; добавлены `test_openapi_contracts.py` и `test_db_smoke.py` (27/27 passed). Пройдено ревью `code-reviewer` (`APPROVE`, закрыты 1 MEDIUM и 3 LOW).
- **2026-12-14:** Выполнен **Этап 2** на ветке `dev`: закрыты LFI/SSRF (`app/core/url_safety.py` с DNS-pinning + стриминговый `fetch_camera_frame`), удалён публичный `/static`, закрыт IDOR в `schedules`, `GET /monitoring/worker-config` закрыт под `admin`, добавлены лимиты пагинации, `Literal`-схемы, нормализация email + `IntegrityError → 409`, async `bcrypt`, `TRUST_PROXY_HEADERS`, единый `creator_id` RBAC; также добавлены `.gitattributes`, `ruff`, `CORS_ORIGINS` и `GET /health` + `healthcheck`. Пройдено security-ревью `code-reviewer` (закрыты все 3 HIGH, 4 MEDIUM, 2 LOW), 87/87 тестов зелёные.
- **2026-12-14:** Выполнен **Этап 3** на ветке `dev`: `DetectionItem`/`EmbeddingItem` в `model.py`, фикс `StageSyncItem`, фикс `truck → Самосвал` и идемпотентный `seed_db.py`, фиксы стейт-машины алертов (`reconcile_violations`, `flag_modified` JSONB, `Project → Alert` `FOR UPDATE` + `populate_existing=True`, детерминированный `ORDER BY` при эскалации, валидация `target_deadline`, `orange-report` 409, `get_current_special_status` 404), фиксы `schedules` (`confirm_schedule`, `user_id` в `AuditTrail`, вынос SQL в `ScheduleRepository`), `refresh` в `update_project`, синхронизация SQL-формулы прогресса в `project_repo.py`; добавлены `test_projects.py`, `test_schedules.py`, `test_alerts.py`, `test_monitoring_schemas.py`. Пройдены ревью и обязательный re-review `code-reviewer` для Этапов 2 и 3 (**APPROVE**), **101/101 тестов зелёные**. В `code-review-gate.md` добавлен обязательный цикл повторного ревью до `APPROVE`.
- **2026-12-14:** Выполнен **Этап 4** на ветке `dev`: вынесено функциональное ядро `app/core/vision_analytics.py` (трекинг ≥2 машин с `idle_pixel_threshold`, 1-к-1 ReID, маппинг `ml_class_names`, защита от `NaN`/быстрой/уехавшей техники), фикс мульти-камерного умножения в `analytics.py`/`analytics_repo.py`/`analytics_service.py`, по-камерная и по-проектная изоляция с `rollback()` и очисткой файлов в `vision.py`/`analytics.py`, вынос PIL/IO в `to_thread` в `monitoring_service.py`; добавлены `test_vision_analytics.py` и `test_monitoring.py`. Пройден полный цикл ревью + re-review `code-reviewer` (**APPROVE**, закрыты 3 HIGH, 4 MEDIUM, 4 LOW), **123/123 тестов зелёные**.
- **2026-12-14:** Выполнен **Этап 5** на ветке `dev` (`937e3bc`): `WorkerConfig` перенесён в PostgreSQL (`worker_configs` singleton `id=1` + атомарный `ON CONFLICT DO UPDATE`), удалены `worker_config.json`, `app/core/worker_config.py` и мёртвое `CameraFrameAnalysis.image_url`; `SystemSetting` реально подключён в `analytics.py` (`yellow_to_red_timeout_hours` и lookback `idle_threshold_minutes` — Вариант Б) и `scheduler.py` (`cleanup_frames_by_policy` с per-project/global `frame_retention_days`); проекты динамически наследуют глобальные настройки до явного override; создана и проверена (`upgrade → downgrade → upgrade`) миграция `bf6f0db74cfd`; добавлены `test_settings_and_worker_config.py` и unit-тест; `code-reviewer`: **APPROVE** (0 CRITICAL/HIGH/MEDIUM, закрыты 2 полезных LOW), **129/129 тестов зелёные**.
- **2026-12-14:** Выполнен финальный **Этап 6** на ветке `dev` (`dbea697`): `APScheduler` перенесён из `app/main.py` в `app/tasks/pipeline.py` (с `stop_scheduler()` + `await engine.dispose()`), добавлена джоба очистки протухших/деактивированных `refresh_tokens`, создан и проверен сборкой лёгкий `Dockerfile.mock`, удалены `DEMO_MODE` и `test_all.py`, закрыты все предупреждения `ruff` по всему `app/` и `tests/`, обновлён `README.md`; `code-reviewer`: **APPROVE** (0 CRITICAL/HIGH/MEDIUM, закрыты 3 из 4 LOW), **132/132 тестов зелёные (77% coverage)**.
- **2026-12-14:** Проведён глубокий post-hardening аудит (`post_hardening_production_audit.md`) и выполнен **Этап 7** на ветке `dev` (`22a3334`): сохранение улик (`is_saved_for_report=True` с сохранением исходного `frame_id` и проверкой владения `project_id`), валидация magic bytes/`Content-Type` в `vision.py`, `ALLOW_MOCK_ML=False` и безопасный `ModelPipeline`, ночной `RED WORK_OFF_SCHEDULE` (с сохранением дневных `YELLOW`-алертов и разграничением `moving_by_class` для статической техники), фикс `PLANNED` без `EQUIPMENT_DEFICIT`, гибкий `min_idle_duration_sec` + по-камерный `IdleDurationTracker`, миграция `d36a794611aa` (`upgrade → downgrade → upgrade`), `tzdata`; пройден полный цикл `code-reviewer` + обязательный re-review (**APPROVE**, закрыты 1 CRITICAL, 2 HIGH, 2 MEDIUM, 3 LOW), **150/150 тестов зелёные**.

- **2026-12-14:** Ветка `dev` (`22a3334`, 9 коммитов по Этапам 0–7) запушена в `origin/dev`; агентские файлы (`AGENTS.md`, `PROGRESS.md`, `.agents/`) разигнорены и добавлены в репозиторий на `dev` (`8a4d4d5`) для продолжения работы с другого устройства.
- **2026-12-14:** Выполнен **Этап 8** на ветке `dev`: блокировки `Project → SpecialStatusWindow/Alert` (`FOR UPDATE` + `populate_existing=True`) и `lock_project_status()`, изоляция ошибок в фоновых циклах, облегчённый `get_alert_by_id`, атомарный `cascade_shift` с синхронизацией `phantom_*` и откатом в `PLANNED`, починка `bulk_sync`, `ACTIVE`-guards и автопереход ОКС в `COMPLETED`, единый `has_project_access` против сохранения прав разжалованных (`creator_id`/`ProjectAssignment`), `LAST_ADMIN_PROTECTED`, фикс `delete_refresh_cookie` на 401 `/auth/refresh` + `settings.COOKIE_NAME`, запрет неактивного `ProjectType`, фикс `department-overview` и `days_current`, границы схем и пагинация `/auth/users` и `/orange-reports`, миграция `237dd5b86c97` (`upgrade → downgrade → upgrade`), unit- и integration-тесты (`test_permissions_and_validation.py`, `test_stage8_regressions.py`); `code-reviewer`: **APPROVE** (0 CRITICAL/HIGH; дополнительно закрыты все 3 MEDIUM и 3 LOW), **161/161 тестов зелёные**, `ruff=0`.

---

## 6. Следующий шаг (точка восстановления после `/compact`)

По команде пользователя переходим к финальному **Этапу 9 — Продакшен-инфраструктура, 24/7 надёжность и безопасность (SRE)** (делаем по одному этапу за раз; `fruit-react/` не трогаем; Этап 10 вне скоупа):
- Параллельный опрос камер (`asyncio.Semaphore` + `asyncio.wait_for` + per-camera circuit breaker + детекция «камера офлайн»), фикс `httpcore` SNI pooling и IPv4 fallback в `url_safety.py`/`vision.py`.
- Батч-очистка файлов + удаление JPEG при `delete_camera` + retention на `camera_interval_analytics`.
- Таймауты БД (`statement_timeout`, `lock_timeout`, `command_timeout`, `pool_recycle`, `pool_timeout`, безопасный пул, без `echo=DEBUG`), rate-limiting (`/login`, `/register`, `/cameras/snapshots`) + кэш/ресайз снимков, удаление `localhost`/`127.0.0.1` из дефолтного `ALLOWED_INTERNAL_CAMERA_HOSTS`.
- Раздельные продакшен Docker-образы (`app` без PyTorch, `worker` с весами, non-root `USER`, без `--reload`), `pg_advisory_lock` + флаг `SEED_DEMO_USERS` в `seed_db.py`, абстракция `FrameStorage` (Local/S3), структурированные JSON-логи (фикс `[ANALYTICS]`), глобальный 500 JSON-обработчик, `/live` + `/ready`, worker healthcheck + `SIGTERM` graceful drain + `misfire_grace_time=30`.
