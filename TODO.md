# FreeHand Fork — TODO и дорожная карта

<!-- routing-audit: untagged items = standard; [route: no-openai] items bypass OpenAI/Codex -->

Рабочий план развития форка `Artemonim/FreeHand` (ветка `dev`, на базе `microsoft/FreeHand` + Windows-форк).

## Принципы и ограничения
- **Ничего не выпиливаем и не ограничиваем:** не удаляем upstream-провайдеров, настройки и существующие вкладки UI;
  все новые возможности добавляем аддитивно в выделенных модулях с минимальными швами в core-файлах, чтобы
  `git merge upstream/main` оставался дешёвым.
- **Self-hosting через worktree:** `G:\GitHub\FreeHand` (`dev`) — боевой editable-корень установленного `freehand`;
  разработка кода ведётся в согласованном оператором worktree (под `G:\GitHub\.worktrees\FreeHand\`), релиз в `dev`
  и `.\run.ps1 update` (`.\run.ps1` без аргументов = `update`; для диагностики использовать `.\run.ps1 status`)
  выполняет оператор, когда FreeHand свободен (подробнее — `AGENTS.md`).
- **Стандарты репозитория:** `src/freehand/runtime/` — строго stdlib-only и Python 3.9+ (импорт `winprocess.py`
  только на Windows `os.name == "nt"`); `src/freehand/web/` — plain JS/CSS без сборки; строки ≤ 120 символов;
  `pyflakes` чистый; тесты офлайн с временным `FREEHAND_HOME`.
- **Модельный контракт (`AGENTS.md`):** любые изменения `tool_specs`, `prompt.md` / `_apply_prompt_notes`
  согласовываются явно и покрываются тестами (`tests/test_tool_descriptions.py`); новые fork-инструменты по
  умолчанию opt-in, чтобы сохранять обратную совместимость upstream-тестов.

---

## Трек 1. Фоновые `bash`-процессы (opt-in auto-background как в Cursor + `bash_jobs`)

**Цель:** перестать терять долгие живые команды (CI, тестовые наборы, сборки) из-за жёсткого wall-clock kill в
`bash`, переводя их в фоновый job с контролем прогресса и явной отменой — по аналогии с `subagent_jobs`.

**Граница модели угроз:** FreeHand — локальный single-user CLI/Desktop/Web инструмент; локальный злоумышленник с
правами того же OS-пользователя (hardlink/symlink-подмена файлов сессии/конфига/логов, локальные FS TOCTOU-гонки)
— вне модели угроз. В модели: валидация `(session_id, job_id)` на Web/REST `tail`/`cancel`, согласованность session
lease между TUI/Web/CLI и нетронутый дефолт `bash_jobs.enabled = false` (см. `AGENTS.md`, Threat-model boundary).

- [x] **1.1. Менеджер фоновых `bash`-джобов (`src/freehand/runtime/bash_jobs.py`, stdlib Python 3.9+)**
  - Хранить потоковый лог в `<session>/bash_jobs/<job_id>/output.log` (объединённый stdout+stderr, как сейчас в
    `agent.py`/`winprocess.py`) и метаданные в `meta.json` через `atomicfile.py`.
  - Две явные ветки управления деревом процессов: на Windows (`os.name == "nt"`) — `winprocess.py` (Job Object /
    `WindowsBashProcess`), на POSIX — `subprocess.Popen(..., start_new_session=True)` + `os.killpg` (как в
    `agent.py`). Никакого безусловного импорта `winprocess` на POSIX.
  - Передача владения process/job handles, открытым логом и временными скриптами менеджеру **до** выхода из
    `finally` / `ExitStack` синхронного `tool_bash`, чтобы `cancel` оставался детерминированным на Windows и POSIX.
  - Различать живой прогресс (поступление байтов в `output.log`) и тишину (`idle_timeout_s`); ограничить размер
    хвоста вывода в байтах/строках.

- [x] **1.2. Opt-in конфиг, перевод в фон и инструмент `bash_jobs` (`runtime/agent.py`, `providers.py`, `session.py`)**
  - Добавить opt-in настройку `"bash_jobs": {"enabled": false, "auto_background": false}` в `agent.DEFAULT_CONFIG`,
    `session.USER_SETTINGS` / валидацию в `session.read_settings()`, `load_config` / `_refresh_optional_tools` и
    `docs/config.md`:
    - при `enabled: false` (дефолт) схема `bash` и поведение kill-on-timeout не меняются ни на байт (сохраняя
      `tests/test_tool_descriptions.py`, `tests/test_runtime.py::test_bash_timeout_kills_process_group`,
      `tests/test_windows_headless.py`, `tests/test_windows_command_shells.py`);
    - при `enabled: true` становятся доступны `background=true` на `bash` (включая Windows-оболочки `powershell`/
      `cmd`, разделяющие `tool_bash`), парный инструмент `bash_jobs` и при `auto_background: true` — автоматический
      перевод в фон по достижении `timeout_s` без убийства процесса.
  - При переходе в фон вернуть `status: "running_in_background"`, `job_id`, путь к `output.log`, длительность и
    ограниченный хвост вывода.
  - Инструмент `bash_jobs` (`action: status | wait | tail | cancel`, `job_ids`, `wait_for: all | any`, `timeout_s`,
    `idle_timeout_s`, `tail_lines`):
    - различать общий `timeout_s` и `idle_timeout_s` тишины вывода (при `idle_timeout_s` процесс остаётся живым);
    - явная семантика просмотра (`status`/`tail`) vs подтверждённой доставки результата (`wait` + pending-индекс
      как в `subagent_jobs.py`: без повторной доставки и без самостоятельных вызовов модели);
    - `cancel` детерминированно завершает дерево процессов.
  - Согласовать модельный контракт: `tool_specs`, `providers.py` (`strict: False` для опциональных полей),
    `REQUIRED_ARGS`, `_run_tool`, условный `_apply_prompt_notes`; в `--no-tools` / `FREEHAND_DISABLE_TOOLS=1` оба
    инструмента отключены.

- [x] **1.3. Жизненный цикл сессии, Web API и тесты**
  - Удерживать session lease на каждый живой `bash_job`; интегрировать с `Hub.busy()`, `Controller.interrupt/close`,
    `ui.py` (TUI), `server.py`, `rewind`/`fork`, headless `freehand -p` / `--resume`, `hooks` и аудитом
    пересекающихся операций (аналоги `active`/`drain`/`deliver` из `subagent_jobs`).
  - Web API (`control.py`, `server.py`): начальный snapshot активных и недавних `bash_jobs` в `Controller.state`/
    `hello` + SSE-события с resync (`jobs_after`/`jobs_resync`) + REST endpoints `tail`/`cancel` строго с проверкой
    `(session_id, job_id)` текущей сессии (без произвольных путей файлов). Обновить `docs/web-ui.md`,
    `docs/workbench.md`.
  - Покрыть `tests/test_bash_jobs.py` и `tests/test_tool_descriptions.py`: выключенный дефолт, `background=true`,
    `auto_background=true`, `status`/`wait(any|all)`/`tail`/`cancel`, `idle_timeout_s` без убийства, cleanup дерева
    процессов (Windows `bash`/`powershell`/`cmd` + POSIX), Ctrl+C / shutdown / reload / `Last-Event-ID` / resume /
    `Hub.busy()` через реальные `freehand -p` и `freehand web`.

---

## Трек 2. `TODO`-tool (`todos.json` — направляющая сессии и прогресс в UI)

**Цель:** дать агенту (особенно в длинных сессиях DeepSeek-Техлида) устойчивый план работы, который переживает
сжатие `transcript.json`, а оператору — наглядный прогресс текущей сессии.

- [ ] **2.1. Модуль `src/freehand/runtime/todotool.py` (stdlib Python 3.9+)**
  - Хранение списка задач сессии в `<session>/todos.json` через `atomicfile.py`.
  - Строгая схема пункта: `id`, `title`, `status` (`pending | in_progress | completed | blocked`), опционально
    `note` / `blocked_reason`; явные операции (`read`/`list`, `replace`/`upsert`, `clear`), лимиты размера и
    отклонение невалидных обновлений без порчи сохранённого файла.

- [ ] **2.2. Подключение инструмента, настройки и восстановление после сжатия**
  - Opt-in настройка `"todo_tool": {"enabled": false}` во всех швах: `agent.DEFAULT_CONFIG`, `session.USER_SETTINGS`,
    валидация в `session.read_settings()`, `load_config`/`_refresh_optional_tools`, `tool_specs`, `providers.py`
    (`strict: False`), `REQUIRED_ARGS`, `_run_tool`, `_apply_prompt_notes`, `docs/config.md` и Settings Web UI. При
    `enabled: false` или `--no-tools` / `FREEHAND_DISABLE_TOOLS=1` инструмент скрыт и вызов отклонён.
  - Явная политика при ветвлении и откате: копировать `todos.json` в **обоих** путях ветвления (`session.fork()` и
    Web/Desktop `Controller.branch()` в `control.py`); при `rewind` сохранять текущий `todos.json` без скрытого
    сброса (с заметкой в состоянии/UI, чтобы пользователь и агент видели актуальный план) и покрыть оба пути тестами.
  - **Восстановление после compaction:** `todos.json` сохраняется на диске и **непосредственно** передаётся в
    следующий model turn после compaction через краткий opt-in `PROMPT_NOTE` с актуальным снимком плана (чтобы тест
    через scripted provider детерминированно доказывал получение плана моделью на следующем ходе).

- [ ] **2.3. События UI и тесты**
  - Пробросить `todos` в `control.py` / `server.py` (начальное состояние `hello` + инкрементальные SSE-события).
  - Покрыть `tests/test_todotool.py`: выключенный дефолт, CRUD/валидация, `--no-tools`, `fork`, персистентность
    при перезагрузке и сквозной сценарий через scripted provider, доказывающий, что ход модели после compaction
    получает актуальный план.

---

## Трек 3. Вкладка «Agents / Jobs / TODO» в side panel (по умолчанию)

**Цель:** видеть в одном месте живых и недавних субагентов, фоновые `bash`-команды и `TODO`-прогресс сессии, не
удаляя существующие вкладки side panel upstream.

- [ ] **3.1. Выделенный фронтенд-модуль (`src/freehand/web/agents_panel.js`, `agents_panel.css`)**
  - Plain JS/CSS без сборки; минимальный шов подключения в `web/index.html`, `web/app.js`, `web/panels.js`,
    `web/workbench.js` и `web/i18n.js`.
  - Сохранить все 4 существующие вкладки side panel (`Changes`, `Files`, `Git`, `Preview` в `panels.js`;
    отдельный dock Terminal не затрагивается) полностью рабочими.
  - Упаковка не требует правок: `pyproject.toml` уже включает `web/*`, а `desktop/scripts/bundle-cli.js` собирает
    весь пакет (`--collect-all freehand`).

- [ ] **3.2. Вкладка по умолчанию и три секции панели**
  - Добавить настройку вкладки side panel по умолчанию с явным порядком выбора: сохранённая доступная вкладка
    `freehand.panelTab` → настроенный default (`Agents`) → fallback `Files` (с чистым empty-state без активной
    сессии и с учётом ожиданий `tests/test_web_layout.py`).
  - Секция **Subagents**: **все** активные субагенты — и фоновые (`background_jobs`), и текущие foreground-вызовы
    (единый snapshot + обработка `tool_start`/`tool_end` с восстановлением после reload) + недавние завершённые
    субагенты из журнала/snapshot с защитой `jobs_after`/`jobs_resync`; `route`, `mode`, длительность, статус,
    кнопка Cancel только для отменяемых фоновых джобов, просмотр/копирование пути артефакта.
  - Секция **Background Bash**: активные и недавние `bash_jobs` из snapshot/SSE (команда, длительность, live-хвост
    вывода, кнопка Stop, путь к логу).
  - Секция **TODO**: список из `todos.json` со счётчиком `done / total` и подсветкой `in_progress` / `blocked`.

- [ ] **3.3. Документация и тесты Web API / UI**
  - Обновить `docs/workbench.md` и `docs/web-ui.md`.
  - Покрыть `tests/test_web_agents_panel.py` (REST/SSE/reload/resync, foreground+background субагенты и загрузка
    новых JS/CSS ассетов), а также адаптировать `tests/test_web_workbench.py` (сейчас ожидает ровно 4 вкладки
    `Changes,Files,Git,Preview`), проверить `tests/test_web_layout.py` и `tests/test_web_interactions.py`.

- [ ] **3.4. Отключить отмену активного хода по одиночному `Esc` в Web/Desktop UI**
  - Убрать мгновенное прерывание выполняющегося хода (и связанных субагентов) по случайному одиночному нажатию
    `Esc` в Web/Desktop UI (оставив явную кнопку Stop и/или opt-in настройку `cancel_on_escape: false` в UI; при
    этом `Esc` по-прежнему закрывает модальные окна, меню и подсказки composer).
  - Покрыть регрессионным тестом в `tests/test_web_interactions.py`: одиночный `Esc` во время активного хода не
    шлёт cancel, а закрытие модальных окон/подсказок по `Esc` сохранено.

- [ ] **3.5. Убрать спам-напоминания `[harness] The user hasn't heard from you in a while`**
  - В `src/freehand/runtime/progress.py` и `runtime/agent.py` флаг `progress_updates` сейчас одновременно включает
    полезную инструкцию `progress.PROMPT` в системном промпте и назойливый silence-инъектор `Reminder()`
    (`REMINDER`), который на длинных оркестрациях с `subagent_jobs(wait)` замусоривает транскрипт десятками
    одинаковых сообщений.
  - Выпилить автоматическую инъекцию `REMINDER` в транскрипт (или вынести её в отдельный opt-in флаг
    `silence_reminders: false` по умолчанию и подавлять при активных `subagent_jobs`), сохранив `progress.PROMPT`
    и обратную совместимость `progress_updates`; обновить `tests/test_progress_updates.py` и
    `tests/test_progress_settings.py`.

- [ ] **3.6. Мягкие уведомления харнесса о размере контекста для ручного compaction (`runtime/agent.py`)**
  - Начиная с **250k токенов** (или `min(250_000, int(0.6 * context_window))` для моделей с меньшим окном) и далее
    каждые **+100k токенов** (250k, 350k, 450k…) вставлять одноразовое мягкое `[harness]`-уведомление вида
    «контекст достиг X / Y токенов; при необходимости очисти `transcript.json` от отработанного мусора».
  - После успешного compaction счётчик порогов пересчитывается от нового размера контекста, чтобы не спамить на
    каждом ходе и не сжигать prompt cache на коротких сессиях; покрыть в `tests/test_compaction.py`.

- [ ] **3.7. Полная экономика команды (`runtime/subagent.py`, `control.py`, `web/app.js`)**
  - Сохранять фактический `usage` (`input_tokens`, `cached_tokens`, `output_tokens`, `reasoning_tokens`) и
    `cost_usd` дочерних субагентов (`Freehand`, `Dsh`, а также доступные поля `Kimi`/`Codex`) в
    `subagents/<id>/meta.json` (сейчас дочерний расход там не фиксируется).
  - Агрегировать и показывать в composer/workbench и сводке сессии отдельно стоимость корневого агента,
    суммарную стоимость субагентов и общую стоимость команды; покрыть в `tests/test_subagent.py`.

- [ ] **3.8. Хронологическая лента инструментов и фикс `[harness]` в заголовке (`web/app.js`, `session.py`)**
  - В `web/app.js` перестать складывать все вызовы инструментов хода в один общий блок `group()` внизу под всем
    текстом: каждый новый текстовый прогресс-блок модели закрывает предыдущий кластер инструментов, а следующие
    инструменты открываются новым компактным блоком *под* этим текстом (текст → шаги → текст → карточка
    субагента).
  - Схлопывать повторяющиеся `subagent_jobs(wait)` (`timed_out` → `ok`) в счётчик/статус внутри карточки
    родительского `subagent` по `job_id`, а не плодить десятки отдельных строк в ленте.
  - В `session.py` исключить служебные `[harness]`-сообщения (например, `[harness] the user interrupted your
    previous turn.`) из автозаголовка и заголовка сессии в сайдбаре/шапке.

- [ ] **3.9. Горизонтальный Multi-Pane Split-Screen — 2–3 сессии рядом (`web/split.js`, `web/app.js`)**
  - Обернуть текущее представление в тонкую оболочку окна (Workspace Shell): единый левый сайдбар, переключатель
    горизонтального сплита (**1 / 2 / 3 колонки рядом** с перетаскиваемыми разделителями) и правая панель
    `Agents / Jobs / TODO`, привязанная к активной панели.
  - В `web/app.js` добавить лёгкий изолированный режим `?pane=1&session=<id>` (скрытый левый сайдбар, компактная
    шапка панели с заголовком/веткой/`✕`, собственный composer и нетронутый `view`), чтобы не рефакторить
    монолитный `app.js` и сохранить совместимость с `upstream/main` и существующими браузерными тестами.
  - В левом сайдбаре: обычный клик открывает сессию в активной панели, `Ctrl+Click` или кнопка `⊞` — в новой
    горизонтальной колонке; подсветка открытых панелей (`P1`/`P2`/`P3`), точки статуса и мини-бейдж работающих
    субагентов.
  - Учесть браузерный лимит HTTP/1.1 (6 соединений на `origin`): синхронизировать панели с оболочкой через
    `postMessage` и мультиплексировать SSE через родительский shell (или `BroadcastChannel`), чтобы 2–3 панели +
    `fetch`-запросы не упирались в лимит.

- [ ] **3.10. Кнопки `#schedule` / `#queue` / `#send`, удаление `#composer-shortcuts` и планировщик промптов**
  - **Кнопки в `#composer .bar`** справа от `#model.chip` в порядке `[#schedule]` (таймер) · `[#queue]` (песочные
    часы) · `[#send]` (мгновенная отправка / `Stop` при `busy && !typed`); inline SVG 24×24 (`stroke-width: 1.7`)
    в `ICONS`, фиксированное присутствие без скачков раскладки, горячие клавиши в `title` (согласовать `Stop`
    с пунктом `3.4`, если отмена по одиночному `Esc` отключена):
    - `#queue`: активна на `busy` при наличии текста/вложений и `"queue"` в `message_modes` (`send("queue")`);
      `disabled` на `idle` / при пустом вводе / загрузке файлов; хоткеи `Enter`/`Ctrl+Enter`/`Shift+Enter`
      сохранить.
    - `#schedule`: активна при непустом тексте/вложениях на `idle`, `busy` и новой сессии; открывает `.pop` с
      пресетами (`+15m`, `+1h`, `+3h`, `Tomorrow 09:00`), `<input type="datetime-local">` (`min=now`, дефолт
      `now+15m` кратно 5 мин), показом локальной TZ/относительного времени и валидацией `run_at > now`.
  - **Удалить `#composer-shortcuts` и `hint()`** из `index.html`, `app.js`, `app.css`, `i18n.js`; сохранить
    `#session-usage` и keep-alive без лишней пустой полосы при скрытом `#session-usage`, а статус
    `state.elsewhere` выводить явно (например, через `#notice` или статусную строку).
  - **Серверный планировщик (`Hub` в `server.py`, `control.py`, `export.py`, `daemon.py`):**
    - персистентное хранение в `<session>/.state/scheduled.json` (атомарная запись) и
      `<session>/.state/scheduled/images/`; фоновый daemon-поток с `threading.Condition.wait` без polling;
    - при старте `Hub` заряжать сохранённые задачи: `run_at > now` → ждать; просрочка ≤60 с → выполнить;
      просрочка >60 с → пометить `status: "missed"` (не запускать самовольно);
    - в `Hub.idle_for()` возвращать `0.0` при наличии активных `status == "scheduled"`, чтобы демон не выходил по
      простою до срабатывания таймера; чистить задачи при удалении сессии;
    - в момент `run_at`: `idle` → `steer`, `busy` → `queue`, `elsewhere`/ошибка → `missed` с причиной.
  - **API, SSE и UI `#outbox`:** `overview.scheduled_messages: true`, `Controller.state().scheduled_messages`,
    `POST /api/sessions/{id}/schedule` (валидация `> now`, лимиты `IMAGES_MAX`/4MB), `PATCH .../schedule/{sid}`,
    `POST .../schedule/{sid}/send-now`, `POST .../unschedule` (409 если уже отправлен),
    `GET .../scheduled-images/{name}` (защита от path traversal), SSE `schedule_changed`; карточки
    `.note.scheduled` / `.missed` в `#outbox` с действиями `Send now`, `Reschedule`, `Take back`.
  - **Тесты:** обновить `tests/test_web_composer.py` и `tests/test_web_e2e.py` под удаление `#composer-shortcuts`,
    добавить детерминированные тесты планировщика (`tests/test_scheduled_prompts.py`: валидация, `idle`/`busy`,
    `send-now`/`PATCH`/`unschedule`/409, рестарт `Hub` + `missed` >60s, `Hub.idle_for()`) и UI-тесты кнопок,
    поповера и `#outbox`.

---

## Трек 4. Усиление контракта субагентов (по итогам 3-вендорного аудита Techlead 2.0)

**Цель:** закрыть два runtime-пробела для делегирующих карточек `Leader` / `Leader safe`: гарантированное
наследование профиля подключения и техническую фильтрацию доступных дочерних маршрутов.

- [ ] **4.1. Явная привязка `provider: "Freehand"` к профилю подключения (`--connection`, опц. `--auth`)**
  - **Опциональный CLI-флаг `--connection <id-or-name>`** (обязательная часть объёма 4.1; карточка `Leader`
    передаёт его явно; `src/freehand/cli.py`, `connections.py`, `session.py`):
    - разрешение id-first, затем уникального имени профиля; неизвестный ID или неуникальное имя → явная ошибка;
    - применение профиля на копии settings через `connections.py` без изменения глобального `active_connection`,
      с переносом `auth`, `provider`, `api_base`, `connection_id`, `gateway`, `model_options` (например,
      `context_window: 420000` из сохранённого профиля ChatGPT вместо кэшированных `272k` на данной машине);
    - явные CLI-флаги (`--model`, `--effort`, `--provider`, `--api-base`, опц. `--auth`) имеют приоритет поверх
      профиля и валидируются (`chatgpt` только на официальном Responses endpoint);
    - **безопасность credentials при смене адреса:** если явный `--api-base` меняет хост/endpoint относительно
      выбранного `--connection`, **не наследовать неявно `api_key_env` / credentials** этого профиля на другой
      сервис (отрицательный тест в `tests/test_key_stays_with_its_service.py`).
  - **Все CLI/runtime-швы:** добавить `--connection` (и `--auth`) в `cli.py::VALUE_OPTIONS` (`first_message`), в
    список `bound` для resumed-сессий (new-only), в `runtime/subagent.py::_FREEHAND_NEW_ONLY` (удаление пары при
    `resume_id`), в `docs/usage.md` (CLI-флаги) и `docs/subagents.md` (`provider_args` карточек).
  - **Синхронизация `AgentRelay`** (строго в `G:\GitHub\.worktrees\AgentRelay` на ветке `dev` с последующим
    promotion в `main` по правилам `G:\GitHub\AgentRelay\AGENTS.md`): обновить `Get-FreehandOptions`, comment-based
    help, `README.md`, `AGENTS.md` и `tests/Invoke-Agent.Freehand.Tests.ps1` (new-only принятие, отказ на
    `-Resume`, отсутствие в `RESUME_HINT`, typed provider args).
  - **Тесты (новый `tests/test_cli.py` или расширение `tests/test_interactive.py`, `tests/test_subagent.py`,
    `tests/test_key_stays_with_its_service.py`):** реальный CLI new/resume с другим активным профилем, positional
    prompt после `--connection`, проверка `auth` + `context_window: 420000`, отсутствие мутации глобального
    default, запрет утечки `api_key_env` при `--api-base`, срез флагов на `resume_id`.
  - **Операторский шаг после выката обоих компонентов:** обновить карточку `Leader` в `~/.freehand/config.json`.

- [ ] **4.2. Технический фильтр маршрутов `allowed_models` и fail-closed контроль провайдеров (`runtime/subagent.py`)**
  - Добавить опциональное поле `allowed_models` (`list[str] | null`) и опциональный `deny_providers` (или
    классификацию запрещённых провайдеров/подключений) в `subagent.models.<alias>`:
    - `null` = нет дополнительного ограничения; `[]` = ноль разрешённых маршрутов;
    - единая эффективная выборка применяется везде: при построении `tool_spec`, выборе `default_model`, одиночном
      `model`, fan-out `models` (отказ всего недопустимого batch до запуска) и `resume_id`;
    - fail-closed валидация эффективного провайдера и FreeHand-подключения на каждом вызове (чтобы переназначение
      разрешённого алиаса на `Codex` или OpenAI/ChatGPT не обходило restricted-изоляцию `Leader safe`, а `Leader`
      физически не мог вызвать `Leader` / `Leader safe`).
  - Проброс ограничения дочернему FreeHand-процессу через env-переменную (`_launch_env`) с пересечением по цепочке
    (повреждённое значение → fail-closed запрет делегирования) и защитой переменной в `runtime/shellenv.py`
    (`GUARD_ENV`).
  - Сохранить поддержку поля в Web Settings: `session.SUBAGENT_ROUTE_FIELDS`, `save_subagent_settings`,
    `tests/test_web_subagents.py`, `docs/subagents.md`.
  - Покрыть `tests/test_subagent.py`: валидация, фильтрация `tool_specs`, `null` vs `[]`, отказ batch/resume/
    `default_model`, смена провайдера у разрешённого алиаса, пересечение env по цепочке и битый env.

---

## Трек 5. Эксплуатация, интеграции и дальний горизонт

- [ ] **5.1. Регулярная синхронизация с `upstream/main`**
  - В выделенном worktree: `git fetch upstream` → `git merge upstream/main` → `uv run pyflakes src tests
    .github/scripts` → Python 3.9 import check →
    `uv run --no-sync python .github/scripts/ci.py parallel --shards 3 -- uv run --no-sync pytest -q --suite=core`
    (POSIX; на native Windows — Windows-срез из `.github/workflows/ci.yml` + Windows-тесты `bash_jobs`/subagents)
    → merge в `dev` → операторский `.\run.ps1 update`.

- [ ] **5.2. Оценка перевода Kimi-карточек субагентов на `provider: "Freehand"` (опционально)**
  - Живой smoke 2026-12-15 (`api_base = https://api.kimi.ai/coding/v1`, `model = kimi-k3.1-pro` в локальном
    профиле; примечание: в `model-metadata.json` для `api.kimi.ai` модель указана как `k3.1-pro` — перепроверить
    при переносе) прошёл без отказа по `User-Agent`.
  - Сравнить `provider: "Freehand"` против `provider: "Kimi"` (Kimi CLI ACP) на реальных ревью-прогонах с учётом
    совместимости таймаутов (`idle_timeout_s` и безлимитные фоновые jobs в `subagent.py` сейчас поддерживаются
    только для `Dsh`/`Kimi` ACP), стабильности, стоимости и удобства транскриптов.

- [ ] **5.3. Эволюция в сторону `G:\GitHub\TechleadBot\docs\DESIGN.md` (без дедлайна)**
  - Использовать Треки 1–4 как боевой полигон механик оркестрации; к отдельному Windows-демону, очереди
    `Workspace Slots`, управляемому Chromium per-project и Android-клиенту переходить только при достижении
    архитектурных границ сессионной модели FreeHand.
