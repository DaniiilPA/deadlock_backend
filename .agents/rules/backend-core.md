---
trigger: always_on
description: BackendHack Core Rules — ограничения, безопасность, тестирование, миграции, окружение и Git-процесс
---

# BackendHack Core Rules («Аргус — СМР»)

## Core Constraints
- **Backend-Only Scope (Current Phase):** Focus development strictly on `BackendHack/` (FastAPI, SQLAlchemy 2.0 async, PostgreSQL 16, Alembic, APScheduler, PyTorch/YOLO `best.pt`, MobileNetV3 ReID, `MockServer`). Only read `../fruit-react/` to verify API contracts (`src/api/rtkApi.ts`); do not modify frontend files unless explicitly requested.
- **Follow Project Architecture:** Strictly maintain `app/api/` → `app/services/` → `app/repositories/` → `app/db/models/` and follow `architecture-first.md`. Never put SQL queries in routers or HTTP objects in services.
- **Unified Data Contracts:** Any `JSONB` field or table written by workers (`app/tasks/`) and read by API (`app/schemas/`) — including `detection_result`, `embeddings_data`, `equipment_summary`, and `alerts.details` — must share the exact same Pydantic contract. Prefer explicit Pydantic models and `Literal`/`StrEnum` over raw `dict[str, Any]` and `str`.
- **Security Invariants:**
  - Never expose internal/worker endpoints under generic `get_current_user` — require `require_roles("admin")` (or remove unused legacy endpoints).
  - Always verify parent ownership (`project_id`) on nested resources (`/projects/{project_id}/schedules/{schedule_id}/...`) to prevent IDOR.
  - Never allow arbitrary local file reads (LFI) or unvalidated SSRF via `camera.stream_url` in `app/tasks/vision.py`; enforce URL validation + host allowlist + `follow_redirects=False`.
  - Enforce pagination bounds (`Query(ge=1, le=200)`, `Query(ge=0)`) on all list endpoints.
- **Non-Blocking Async:** Offload CPU/IO-heavy operations (ML inference, PIL rendering, disk I/O, `bcrypt`) via `asyncio.to_thread` / `anyio.to_thread`.
- **Schema & Migrations:** Every change to `app/db/models/` must include an Alembic migration (`alembic/versions/`) and proper DB-level constraints/indexes (`UNIQUE`, partial unique, composite indexes). Verify every new migration with `alembic upgrade head` → `alembic downgrade -1` → `alembic upgrade head` against the test DB.
- **Testing Discipline (`pytest`):**
  - Every bugfix or security fix must include a regression test that reproduces the bug (would fail before the fix and passes after).
  - Run tests against isolated `app_db_test` (with `SAVEPOINT` rollback per test) and pure unit tests without DB or `best.pt`. Never pollute the live dev database.
- **Local Environment (Windows PowerShell 5.1):**
  - Always run Python/pytest/alembic using `BackendHack\.venv\Scripts\python.exe` (never system `python`).
  - When searching/listing files in `BackendHack/`, always exclude `.venv`, `storage`, `dataset`, `__pycache__`, and `.git`.
  - Use `;` (not `&&`) in PowerShell 5.1 commands.
- **Incremental Development:** Implement fixes, cleanups, and upgrades step by step in small logical stages (tracked in `BackendHack/PROGRESS.md`) rather than attempting a massive rewrite in one turn.

## Git Workflow
- **Branches:** Always work on `dev` in `BackendHack/`. Never commit, merge, or push directly to `main` without explicit user approval. Merge verified upgrades from `dev` into `main` only when explicitly approved.
- **Progress Tracking:** Read `BackendHack/PROGRESS.md` at the start of each session or after `/compact`. After completing each logical stage, update `BackendHack/PROGRESS.md` with current status, modified modules, test results, and next steps before committing.
- **Commits & Push:** After passing `code-review-gate.md` (including green `pytest` and subagent review for stage completions), commit changes on `dev` (`git add` + `git commit`). Push to `origin dev` only when requested or approved by the user.
- **Safety:** Never commit `.env`, ML weights (`*.pt`, `*.pth`, `*.onnx`), generated frames (`storage/`), or temporary scripts/dumps; keep `.gitignore` up to date. (`AGENTS.md`, `PROGRESS.md`, and `.agents/` are intentionally tracked on `dev` for cross-device continuity.)
- **Commit Messages:** Write concise conventional commit messages (e.g., `fix: align detection_result schema with vision worker`, `security: block LFI and SSRF in vision frame fetcher`).
