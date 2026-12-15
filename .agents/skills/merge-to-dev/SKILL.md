---
name: merge-to-dev
description: >-
  Сливает выбранную(ые) чистую(ые) ветку(и) feat/*/fix/* в live-ветку dev
  репозитория FreeHand, проверяет сборку/тесты при merge-коммите и при
  простое приложения выполняет .\run.ps1 update. Используй только по явному
  вызову /merge-to-dev или прямой просьбе слить ветку и обновить FreeHand;
  завершение задачи само по себе не повод.
disable-model-invocation: true
---

# Слить ветку(и) в `dev` и обновить FreeHand

Запускать из **внешнего** харнесса (Codex / Cursor / отдельный CLI-терминал),
когда `freehand-desktop` свободен (`idle`): активный ход внутри самого FreeHand
заблокирует `.\run.ps1 update` с кодом `2` (`Busy`).

## 1. Найти live-корень `dev` и проверить состояние

1. Найди путь к worktree ветки `dev` (`$devRoot`) через
   `git worktree list --porcelain` (строка `branch refs/heads/dev`). Не угадывай
   путь по имени каталога. Если `dev` в detached HEAD — остановись и доложи.
2. Проверь чистоту `$devRoot`:
   `git -C "$devRoot" --no-optional-locks status --porcelain=v1 --untracked-files=all`.
   - Если в `$devRoot` есть незакоммиченные правки: **не используй `stash`,
     `reset` или `force`**. Закоммить их можно только если пользователь явно
     подтвердил эти правки в текущем запросе; иначе остановись и перечисли
     изменённые файлы.
3. Определи целевую(ые) ветку(и):
   - По умолчанию обрабатывай **только явно указанные пользователем** ветки
     (например, `feat/anywhere-invoked-skills`).
   - Для каждой ветки проверь чистоту её worktree (если есть). Грязный worktree
     пропусти и сообщи об этом.
   - Проверь базу ветки (`git merge-base <branch> dev` vs `main`). Если ветка
     ответвлена от `main`/`upstream/main` как отдельный upstream-PR и не является
     веткой поверх `dev`, **не сливай её автоматически** — предупреди и пропусти,
     если пользователь не подтвердил именно её.

## 2. Слияние в `dev` (в `$devRoot`)

Обрабатывай целевые ветки по одной, строго в `$devRoot`:

1. Сохрани `prior=$(git -C "$devRoot" rev-parse HEAD)`.
2. Если `git -C "$devRoot" merge-base --is-ancestor <branch> dev` (exit 0) —
   ветка уже в `dev`, пропусти.
3. Если `git -C "$devRoot" merge-base --is-ancestor dev <branch>` (exit 0,
   чистый fast-forward):
   - выполни `git -C "$devRoot" merge --ff-only <branch>`.
4. Иначе (требуется merge-коммит):
   - выполни `git -C "$devRoot" merge --no-commit --no-ff <branch>`;
   - конфликты разрешай осмысленно (сохраняя смысл обеих сторон, без слепого
     `ours`/`theirs`; неоднозначный продуктовый выбор уточни у пользователя);
   - прогони проверки из `AGENTS.md` в `$devRoot` (с изолированным `FREEHAND_HOME`
     для pytest, никогда не трогая `~/.freehand/`):
     - `uv run --no-sync pyflakes src tests .github/scripts`
     - `node --check` по затронутым JS-файлам (`src/freehand/web/*.js`,
       `desktop/*.js`)
     - Python 3.9 runtime import check из `AGENTS.md`
     - целевой `uv run --no-sync pytest -q <релевантные тесты>`
   - только при зелёных проверках проиндексируй разрешённые файлы и сделай
     `git -C "$devRoot" commit`.
5. **Запрещено:** `git push`, `git reset`, `git checkout --force`,
   `git branch -D` без явного отдельного поручения пользователя.

## 3. Уборка worktree (только если запрошено)

Если пользователь попросил убрать влитый worktree:
1. Убедись, что worktree чист и `git -C "$devRoot" merge-base --is-ancestor <branch> dev`
   возвращает `0`.
2. Выполни `git -C "$devRoot" worktree remove "<path>"`.
3. Локальную ветку удаляй только через безопасное `git -C "$devRoot" branch -d <branch>`
   и **не удаляй** ветки, привязанные к отдельным upstream-PR (`origin/*`), без
   явного списка от пользователя.

## 4. Обновление установленного FreeHand (`.\run.ps1 update`)

Если пользователь не указал пропустить обновление:
1. В `$devRoot` проверь `pwsh -NoProfile -File .\run.ps1 status`.
2. Убедись, что `$devRoot` чист, и запусти `pwsh -NoProfile -File .\run.ps1 update`.
3. Если `run.ps1 update` вернул код `2` (`Busy`): **не убивай процессы
   FreeHand**. Зафиксируй в отчёте, что merge в `dev` выполнен, а обновление
   отложено до простоя, и укажи точную команду
   `pwsh -NoProfile -File .\run.ps1 update`.

## 5. Отчёт

Сообщи:
- `prior -> HEAD` в `dev` и режим интеграции (`ff-only` / `merge-commit`) по
  каждой ветке;
- разрешённые конфликты и результаты проверок (если был merge-коммит);
- удалённые/пропущенные worktree и причины пропуска;
- результат `.\run.ps1 update` (`STATUS=...`);
- явное подтверждение, что `git push` не выполнялся.
