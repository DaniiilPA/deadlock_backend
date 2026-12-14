---
name: context-handoff
description: >-
  Use this skill when finishing a work milestone, before running /compact,
  or when the user asks to save/checkpoint current progress into PROGRESS.md
  so a future session can resume cleanly without losing context.
---

# Context Handoff (`PROGRESS.md`)

Процедура фиксации текущего состояния `BackendHack` перед обнулением/сжатием контекста или в конце логического этапа.

## Шаги

1. Прочитай актуальный [PROGRESS.md](../../../PROGRESS.md).
2. Проверь фактическое состояние Git (не по памяти):
   - `git branch --show-current` (убедись, что активна ветка `dev`)
   - `git status --short`
   - `git log -n 3 --oneline`
3. Обнови `PROGRESS.md`:
   - **Текущий статус:** актуализируй фазу, активную ветку, дату и краткий итог.
   - **Чеклисты треков:** отметь выполненные задачи `[x]`, добавь новые выявленные проблемы или отложенные решения.
   - **Лог выполненных шагов:** добавь 1–3 коротких пункта с датой, затронутыми модулями и результатами тестов.
   - **Следующий шаг:** сформулируй 1 конкретное действие для старта следующей сессии.
4. Убедись, что `.env`, `*.pt`, `storage/` и временные файлы не попадают в индекс Git (`AGENTS.md`, `PROGRESS.md` и `.agents/` отслеживаются в ветке `dev` для переноса контекста между устройствами).
