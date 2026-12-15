# PROGRESS.md — Трекер и база контекста `BackendHack` («Аргус — СМР»)

> **Назначение файла:** единая точка восстановления контекста после `/compact`, в новой сессии или на другом устройстве.
> **В начале сессии:** прочитай этот файл и [AGENTS.md](./AGENTS.md).
> **Цель проекта (актуализирована 2026-12-14):** довести бэкенд до **чистого, технически грамотного и завершённого состояния для GitHub / портфолио** (чтобы можно было показывать как инженерный опыт и возвращаться перечитывать свой код). **Enterprise-прод (S3, rate-limiting, RTSP/ByteTrack, мульти-инстанс SRE) сознательно исключён.**

---

## 1. Текущий статус

- **Активная зона разработки:** `BackendHack/` (только бэкенд; `fruit-react/` — только read-only сверка 34 живых контрактов `src/api/rtkApi.ts`).
- **Активная Git-ветка (`BackendHack`):** `dev` (синхронизирована с `origin/dev`, дата чекпоинта: `2026-12-15`; `main` на `b15fc10` не тронут до явного одобрения мёрджа).
- **Состояние проверок:** `pytest` — **191/191 passed** (`app_db_test` + `SAVEPOINT`), `ruff check app tests seed_db.py` — **0 ошибок**, `compileall=0`, Alembic head — `237dd5b86c97` (все миграции проверены `upgrade → downgrade → upgrade`).
- **Текущая фаза:** **Все этапы 0–12 + обновление `README.md` (`33d0a68`) + чистка комментариев/docstring завершены** (`APPROVE` от независимого `code-reviewer` на каждом этапе; финальный архитектурный аудит поднял оценку с `7.2/10` до **`9.3/10`** — 0 утечек слоёв, 0 циклических импортов, 0 дублей в репозиториях, 0 кириллицы в комментариях/docstring, 34/34 ручки `fruit-react` совместимы).
- **Агентская инфраструктура:** `AGENTS.md`, `PROGRESS.md` и `.agents/` (`rules/` + `skills/`) отслеживаются в Git на ветке `dev` для работы с любого устройства.

---

## 2. Базовое ТЗ и зафиксированные продуктовые решения

Источник: исходное ТЗ (`логика.txt`) + подтверждения пользователя:
1. **Роли и права:**
   - **Прораб (`foreman`):** не создаёт ОКС; настраивает этапы, сроки и технику в `DRAFT` (из шаблона + руками через `bulk_sync`); запускает этапы; видит `YELLOW`-статус и устраняет отклонения.
   - **Инженер (`engineer`):** привязан к ОКС; единственный реагирует на `RED`-алерты (`FALSE_ALARM` / `PURPLE_STATUS` / `ORANGE_STATUS`), закрывает спецстатусы, оформляет `OrangeStatusReport`, делает каскадный сдвиг (`cascade_shift`) и досрочное закрытие этапов.
   - **Департамент / Админ (`admin`):** создаёт ОКС, привязывает команду по UUID/Email, выдаёт роли аккаунтам, видит все стройки и сводную аналитику.
2. **Светофор и 5 категорий нарушений:**
   - `GREEN` (норма) → `YELLOW` (буфер прораба с самоисцелением; при просрочке `yellow_to_red_timeout_hours` из `SystemSetting` эскалируется в `RED`) → `RED` (вызов инженера, не автозакрывается).
   - **«Вечно жёлтые» (`escalation_hours = None`):** избыток техники `EQUIPMENT_SURPLUS` (`>= +2`) и простой вспомогательной (`allowed_equipment`) техники — не эскалируются в `RED`.
   - **Таймеры:** единый настраиваемый `yellow_to_red_timeout_hours` из `SystemSetting` + гибкий `min_idle_duration_sec` в `worker_configs` (дефолт `30с` для шоукейса/демо).
   - **Спецстатусы (`PURPLE` / `ORANGE`):** воркер **продолжает** фиксировать нарушения в БД для карточки проекта, светофор держится в цвете спецстатуса; короткий фикс гарантирует, что при закрытии спецстатуса / `cascade_shift(BASE, close_special_status=True)` накопленный за время спецстатуса алерт не отбрасывает проект обратно в `RED`.
   - **5 категорий:** `EQUIPMENT_IDLE`, `EQUIPMENT_DEFICIT`, `EQUIPMENT_MISMATCH`, `EQUIPMENT_SURPLUS`, `WORK_OFF_SCHEDULE` (самовольный старт `PLANNED`, ночные часы `22:00–07:00 MSK` настраиваются в `SystemSetting`, срыв сроков `DELAYED`).
3. **Неприкосновенные контракты:** все **34 живые ручки `fruit-react/src/api/rtkApi.ts`** сохраняют пути, методы и обратную совместимость (защищено [test_openapi_contracts.py](./tests/unit/test_openapi_contracts.py)).

---

## 3. Завершённые этапы (Этапы 0–12, в `origin/dev`)

- [x] **Этап 0 (`73701bc`) — Каркас `pytest` и testability-рефакторинг:** `app_db_test` + `SAVEPOINT`, безопасный `alembic/env.py`, `create_app()`, ленивый `get_ml_pipeline()`, валидация `JWT_SECRET_KEY`.
- [x] **Этап 1 (`e54a6c7`) — Зачистка мёртвого кода (56 → 46 ручек):** удалены 10 лишних ручек, 13 схем, `UploadFile` из сервиса, `fix_model.py`, `test.png`; добавлен контрактный тест OpenAPI.
- [x] **Этап 2 (`ee1b93f`) — Безопасность:** `app/core/url_safety.py` (анти-LFI/SSRF + DNS pinning + streaming), удаление `/static`, фикс IDOR в `schedules`, `admin` на `worker-config`, пагинация, `Literal`-схемы, async `bcrypt`, `CORS_ORIGINS`, `ruff`, `/health`.
- [x] **Этап 3 (`da11096`, `ddd36d3`) — Критические баги API, алертов, графиков:** `DetectionItem`/`EmbeddingItem`, фикс `truck → Самосвал` и идемпотентный `seed_db.py`, фикс `reconcile_violations` (сохранение `RED` и `escalate_at`), `FOR UPDATE` (`Project → Alert`), `orange-report → 409`, `user_id` в `AuditTrail`, паритет формулы прогресса.
- [x] **Этап 4 (`473d5eb`) — Ядро аналитики и мультикамеры:** `app/core/vision_analytics.py` (≥2 машин с `idle_pixel_threshold`, 1-to-1 ReID, `ml_class_names`), фикс мультикамерного умножения (`camera_id=None`), по-камерная/по-проектная изоляция с `rollback()`, `asyncio.to_thread` для PIL/IO.
- [x] **Этап 5 (`937e3bc`) — `worker_configs` в PostgreSQL + `SystemSetting`:** перенос `worker_config.json` в БД, подключение `SystemSetting` к `analytics.py` и `cleanup_frames_by_policy`, миграция `bf6f0db74cfd`.
- [x] **Этап 6 (`dbea697`) — `APScheduler` в `worker` и зачистка:** перенос планировщика в `app/tasks/pipeline.py`, очистка `refresh_tokens`, `Dockerfile.mock`, удаление `test_all.py` и `DEMO_MODE`, `ruff=0` по всему репо.
- [x] **Этап 7 (`22a3334`) — Пайплайн, улики и ночной режим:** пининг кадров-улик (`is_saved_for_report=True`), проверка magic bytes, fail-closed `ModelPipeline`, ночной `RED WORK_OFF_SCHEDULE` (с сохранением дневных `YELLOW` и защитой статических кранов/насосов), гибкий `min_idle_duration_sec` (`30с`), миграция `d36a794611aa`.
- [x] **Этап 8 (`403a068`) — Бизнес-логика, транзакции, RBAC и валидация:** `FOR UPDATE` + partial unique `uq_active_special_window_per_project`, атомарный `cascade_shift` + синхронизация `phantom_*`, единый `has_project_access` (отзыв прав у разжалованных + `LAST_ADMIN_PROTECTED`), починка `bulk_sync` и перехода ОКС в `COMPLETED`, `Set-Cookie: Max-Age=0` при 401 на `/auth/refresh` + динамический `COOKIE_NAME`, фикс KPI `department-overview` и `days_current`, границы валидации, миграция `237dd5b86c97`.
- [x] **Этап 9 (`7bf73cf`) — Надёжность БД, камер и блокировок:** защита от `ForeignKeyViolationError` по висячим `frame_id` (`_sanitize_violation_frames` в `sync_violations`, `check_and_escalate_alerts`, фильтр в `resolve_alert`), защита первичных и вторичных кадров-улик `OPEN`-алертов в `delete_expired_report_frames`, `passive_deletes=True` на `Camera` + блокировка `Project → Camera` и удаление JPEG с диска в `delete_camera`, fast-path без `FOR UPDATE`-лока в `sync_stage_statuses` + `ORDER BY Project.id ASC`, запрет автостарта `PLANNED` поверх `DELAYED`/`IN_PROGRESS`, фильтр `Project.status == "ACTIVE"` при эскалации и автозакрытие `YELLOW` при переходе ОКС в `COMPLETED`.
- [x] **Этап 10 (`efee9df`) — Логика ML-пайплайна и соответствие ТЗ:** спавн треков на промежуточных кадрах `1..N-2` (`origin_step` + `idle_origin_step_by_class` для точного расчёта длительности простоя), защита статической техники от ложного `moving_by_class` на последнем кадре, фильтр `Camera.is_active == True` + честный по-камерный `ROW_NUMBER()` + отсечение 1-кадровых камер до расчёта `latest_frame_ts`/дедупликации, `IdleDurationTracker` от `frames[-1].captured_at` + `retain_projects()`, `RED_SEVERITY_BONUS = 1000`, «вечно жёлтые» (`escalation_hours=None`) для `EQUIPMENT_SURPLUS` и простоя только `allowed_equipment`, подавление эскалации и очистка фоновых `recorded_during_special_status`-алертов при закрытии/истечении/сдвиге спецстатуса, верхнеуровневый `is_critical_path` для UI-бейджа, `min/max` в `utils.py`, MIME-детекция в `imaging.py`, summary в `schedules.py` и `COOKIE_SECURE` для локального `docker-compose.yml`.
- [x] **Этап 11 (`8fb37f0`) — Чистота границ слоёв `core` / `api` / `tasks`:** перенос `AppException` и auth-исключений в `app/core/exceptions.py` + `ForbiddenException(403)`, перенос cookie-хелперов в `app/api/cookies.py` (0 импортов `fastapi` в `app/core/`), разбиение `vision_analytics.py` на `app/core/vision_tracking.py` + `app/core/site_compliance.py` (`ViolationCandidate`, `ComplianceConfig`, без обратного импорта `app.schemas`), вынос 4 SQL-запросов из `vision.py`/`analytics.py` в `MonitoringRepository`/`ProjectRepository`, `commit: bool = True` в `AlertService.sync_violations` + единый явный `commit()` в `analytics.py`, убран `logging.basicConfig()` с уровня импорта (`[%(name)s]` в entrypoint'ах и `lifespan`), переход на `logger.exception` и автоматический AST-тест чистоты слоёв (`tests/unit/test_architecture_layers.py`).
- [x] **Этап 12 (`1fa753f`) — Декомпозиция сервисов, репозиториев и схем:** выделен `SpecialStatusService` (`app/services/special_status_service.py`) с переиспользованием в `AlertService.resolve_alert`, `ScheduleService.cascade_shift` (чинит запись `SPECIAL_STATUS_CLOSED` в `AuditTrail`), `api/special_statuses.py` и `scheduler.py`; убраны дубли в репозиториях/сервисах (единый `ProjectRepository.get_by_id(..., for_update=False)`, единый `get_active_special_window`, `DictionaryService.upsert_settings`, удалены `get_active_alert_by_project`, `get_open_alert_summaries`, `get_project_settings`, дубли `get_active_project_ids`/`get_open_alerts_by_project` и мёртвый `cleanup_old_frames`); унифицированы 403/404 в `dependencies.py` (`ForbiddenException`/`ProjectNotFoundException`/`EntityNotFoundException`) и убран двойной RBAC в `special_statuses.py`; введены `@dataclass ProjectRegistryRow` и `ACTIVE_STAGE_PROGRESS_CAP = 0.95`; `get_department_counts` объединён в 1 запрос с `FILTER (WHERE ...)`; типизированы `EquipmentSummary`, `AlertViolationItem`, `AlertDetails`, `list[CameraSnapshotResponse]` и убраны все мутабельные дефолты в `app/schemas/` (под защитой AST-теста).
- [x] **Освежение `README.md` (`33d0a68`):** добавлены Mermaid-схема архитектуры и блок ключевых инженерных решений; актуализированы заметки по `ALLOW_MOCK_ML=false`, правам ролей (`engineer` vs `foreman`), `COOKIE_SECURE=false` в `docker-compose.yml` и команде `ruff`.
- [x] **Чистка комментариев и docstring (EN-only):** все `#`-комментарии и docstring по всему `BackendHack/` (`app/`, `tests/`, `seed_db.py`, `.gitignore`) приведены к лаконичному английскому (0 кириллицы, убраны `Per ТЗ`, очевидные/исторические/пошаговые комментарии; 364 → 78 `#`-комментов, 2.8% → 1.1% от кода); оставлены только инженерные WHY-инварианты и JSONB-контракты; почищены 4 хакатоновских Swagger `summary`, снят UTF-8 BOM с миграции `a1b2c3d4e5f6`.

---

## 4. Оставшийся план (4 этапа: Блок А — логика/баги, Блок Б — архитектура/качество кода)

Сформировано по итогам 3-субагентного аудита (`current_state_architecture_audit.md` + `pipeline_diff_and_logic.md`):

### Блок А. Логика и отсутствие багов

- [x] **Этап 9 — Надёжность БД, камер и блокировок («чтобы не падало на ровном месте»):**
  - Защита от вечного `ForeignKeyViolationError` по висячим `frame_id` в `Alert.details["violations"]` (`sync_violations`, `check_and_escalate_alerts`, `resolve_alert`) + защита первичных и вторичных кадров `OPEN`-алертов в `delete_expired_report_frames`.
  - `passive_deletes=True` на `Camera.frame_analyses`/`interval_analytics` + блокировка `Project → Camera` и удаление JPEG-файлов с диска в `MonitoringService.delete_camera`.
  - Фикс утечки `FOR UPDATE`-лока в `ScheduleService.sync_stage_statuses` (fast-path без лока на no-op тиках и гарантированное закрытие транзакции) + `.order_by(Project.id.asc())` в `get_active_project_ids()`.
  - Запрет автостарта следующего `PLANNED`-этапа поверх `DELAYED`/`IN_PROGRESS` в `sync_stage_statuses`.
  - Фильтр `Project.status == "ACTIVE"` в `get_alerts_ready_to_escalate` / `check_and_escalate_alerts` + автозакрытие `YELLOW`-алерта при переходе проекта в `COMPLETED`.

- [x] **Этап 10 — Логика ML-пайплайна и соответствие ТЗ («чтобы алерты вели себя честно»):**
  - В `analyze_camera_motion`: инициализация треков на промежуточных кадрах `1..N-2` (`origin_step` + `idle_origin_step_by_class`) + не засчитывать неподвижные `STATIC_EQUIPMENT_CLASSES`, замеченные только на последнем кадре, в `moving_by_class`.
  - Фильтрация `Camera.is_active == True` и по-камерный `ROW_NUMBER()` в `analytics.py`, исключение 1-кадровых упавших камер до `latest_frame_ts` и `deduplicate_equipment_across_cameras` (нет «призрачной техники»), расчёт длительности в `IdleDurationTracker` по `frames[-1].captured_at` + `retain_projects()` для очистки ключей завершённых проектов.
  - Фикс приоритетов в `alert_rules.py` (`RED_SEVERITY_BONUS = 1000`, чтобы `RED` всегда выигрывал у `YELLOW` в `trigger_type`/`trigger_frame_id`).
  - «Вечно жёлтые» по ТЗ (`escalation_hours = None` для `EQUIPMENT_SURPLUS` и простоя только `allowed_equipment`); фикс `PURPLE`/`ORANGE` (подавление эскалации во время спецстатуса и закрытие фоновых `recorded_during_special_status`-алертов при `close_special_status` / `check_and_expire_special_statuses` / `cascade_shift(..., close_special_status=True)`).
  - Бейдж `is_critical_path` на верхнем уровне violation для `AlertDecisionModal.tsx`; мелкие штрихи (`min/max` для `time_elapsed` в `utils.py`, MIME для PNG/WEBP/BMP/GIF в `imaging.py`, summary в `schedules.py:106`, `COOKIE_SECURE=${COOKIE_SECURE:-false}` в `docker-compose.yml` и комментарий в `.env.example`).

### Блок Б. Качество кода и чистота архитектуры

- [x] **Этап 11 — Чистота границ слоёв `core` / `api` / `tasks` («строго в одну сторону»):**
  - Перенос `AppException` и auth-исключений из `app/core/security.py` в `app/core/exceptions.py` + новый `ForbiddenException` (`403, FORBIDDEN`); перенос `set_refresh_cookie`/`delete_refresh_cookie` в `app/api/cookies.py` (0 импортов `fastapi` в `app/core/`).
  - Убран обратный импорт `app.schemas.alerts` (через `@dataclass ViolationCandidate`), файл `vision_analytics.py` разбит на `app/core/vision_tracking.py` и `app/core/site_compliance.py` (с `@dataclass ComplianceConfig`).
  - Вынесены 4 прямых SQL `select()` из `app/tasks/vision.py` и `analytics.py` в `MonitoringRepository`/`ProjectRepository`; добавлен `commit: bool = True` в `AlertService.sync_violations` и явный единый `commit()` в `analytics.py`.
  - Убран `logging.basicConfig()` с уровня импорта модулей (настройка только в `__main__` и `lifespan` с форматом `[%(name)s]`) + `logger.exception` вместо `logger.error("...: %s", e)` + автоматические AST-тесты `tests/unit/test_architecture_layers.py`.

- [x] **Этап 12 — Декомпозиция сервисов, репозиториев и схем («без дублей и God-файлов»):**
  - Выделен `SpecialStatusService` из `AlertService` и переиспользован в `AlertService.resolve_alert`, `ScheduleService.cascade_shift` (с записью `SPECIAL_STATUS_CLOSED` в `AuditTrail`), `api/special_statuses.py` и `scheduler.py`.
  - Убраны дубли в репозиториях и сервисах: единый `ProjectRepository.get_by_id(..., for_update=False)`, единый `AlertRepository.get_active_special_window`, `DictionaryService.upsert_settings`, удалены дубли `get_active_alert_by_project`, `get_open_alert_summaries`, `get_project_settings`, `ScheduleRepository.get_active_project_ids`/`get_open_alerts_by_project`, `get_alert_service` в `special_statuses.py` и мёртвый `MonitoringService.cleanup_old_frames`.
  - Унифицированы 403/404 в `app/api/dependencies.py` и сервисах через `ForbiddenException`/`ProjectNotFoundException`/`EntityNotFoundException`, убран двойной RBAC-запрос в `special_statuses.py`, введены `@dataclass ProjectRegistryRow` + общая константа `ACTIVE_STAGE_PROGRESS_CAP = 0.95`.
  - Типизированы `equipment_summary` (`EquipmentSummary` — валидация на запись и чтение) и `alerts.details` (`AlertViolationItem`/`AlertDetails`), убраны все мутабельные дефолты в `app/schemas/`, `get_project_cameras_snapshots` возвращает `list[CameraSnapshotResponse]`, 3 запроса `get_department_counts` объединены в 1 запрос с `FILTER (WHERE ...)`.

---

## 5. За рамками текущего скоупа (не делаем)
- Enterprise SRE: S3-хранилище кадров, rate-limiting, отдельные prod Docker-образы без PyTorch, `pg_advisory_lock`, DB `statement_timeout`/`lock_timeout`, JSON-логи для ELK/Grafana, circuit breaker / параллельный `Semaphore` на десятки камер.
- RTSP/MJPEG-захват и ByteTrack/BoT-SORT.
- Авто-подсчёт `time_lost_hours` во время `ORANGE` и правки фронтенда `fruit-react/`.

---

## 6. Следующий шаг
Все этапы 0–12 и `README.md` запушены в `origin/dev`. По команде пользователя в следующей сессии можно: добавить GitHub Actions CI, прогнать живой smoke-тест `docker compose up --build` и/или влить `dev → main`.
