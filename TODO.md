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
  согласовываются явно и покрываются тестами (`tests/test_tool_descriptions.py`).
- **Включено по умолчанию (opt-out политика форка):** все фичи и инструменты, которые мы вводим в форке, **должны
  быть включены по умолчанию** (`enabled: true`, `auto_background: true`), а не прятаться за ручным opt-in.
  Отключение остаётся opt-out (`enabled: false` в конфиге или единый флаг `--vanilla` для A/B бенчмарков и
  сравнения с upstream FreeHand); upstream-тесты дефолтов обновляются или запускаются с явным `enabled: false`.
- **Лицензионная чистота:** ядро форка — **MIT** с обязательным сохранением `Copyright Microsoft Corporation`;
  при интеграции или заимствовании сторонних клиентов/библиотек допустимы пермиссивные лицензии (MIT,
  Apache-2.0, BSD), **паразитные копилефт-лицензии (AGPL / GPL) запрещены**.

## Уже выполнено в `dev` (сверх Трека 1)
- [x] **Запуск Desktop вне caller job (`4f171f3`):** `build.ps1` запускает Desktop через Scheduled Task.
- [x] **Звуковые уведомления завершения хода (`9863808`):** отдельные записи `done` / `question` на конце хода.
- [x] **Харнесс H1–H4 (`a208a03`):** фикс `_fingerprint` Windows Python 3.13, не-git `workspace audit`,
  наследование `trust` для linked git worktree в `freehand -p`, exponential backoff + jitter на OpenRouter 429.
- [x] **Харнесс H5–H8, H10 (`34938b8`):** базовый `subagent_usage.py` ledger, фикс спама `progress_reminder`
  (пауза на tool/background jobs, cooldown 300s, cap `MAX_REMINDERS=3`), защита `run.ps1 update` от убийства
  активных сессий, стартовая диагностика/stagger DSH ACP, прогресс-ориентированный `idle_timeout_s` для всех
  провайдеров и `auto_background`.
- [x] **Чувство времени и AX (`e8ed663`, `81f47e2`, `6aac542`):** локальные часы `HH:MM`, `run` vs `session` и
  блок `subagents` в `status_line`; встроенный `view_image`, порядок изображений и модальности маршрута;
  реестр оригинальных сообщений пользователя `user_origins` и `prev request` в статус-строке.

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

**Инварианты Трека 2:**
- Источник истины — `todos.json` конкретной сессии под существующей арендой (модель local single-user из `AGENTS.md`).
  Обновление проверяется целиком до атомарной записи; UI получает только сохранённое состояние. Ветки независимы.
- Включённый `todo` передаёт непустой план как данные в одном ограниченном снимке в конце основного промпта
  перед каждым обычным запросом модели, включая первый после compaction, checkpoint, rewind или перезапуска.
  Снимок не накапливается в истории и исчезает при очистке или отключении инструмента.
- Settings и компактный индикатор прогресса Web/Desktop работают без отдельной вкладки. Список задач во вкладке
  Agents относится к Треку 3.

- [x] **2.1. Модуль `src/freehand/runtime/todotool.py` (stdlib Python 3.9+)**
  - Хранение списка задач сессии в `<session>/todos.json` через `atomicfile.py`.
  - Строгая схема пункта: `id`, `title`, `status` (`pending | in_progress | completed | blocked`), опционально
    `note` / `blocked_reason`; явные операции (`read`/`list`, `replace`/`upsert`, `clear`), лимиты размера и
    отклонение невалидных обновлений без порчи сохранённого файла.

- [x] **2.2. Подключение инструмента, настройки и восстановление после сжатия**
  - Настройка `"todo_tool": {"enabled": true}` (**включено по умолчанию**, opt-out `enabled: false` / `--vanilla`) во
    всех швах: `agent.DEFAULT_CONFIG`, `session.USER_SETTINGS`, валидация в `session.read_settings()`,
    `load_config`/`_refresh_optional_tools`, `tool_specs`, `providers.py` (`strict: False`), `REQUIRED_ARGS`,
    `_run_tool`, `_apply_prompt_notes`, `docs/config.md` и Settings Web UI. При `enabled: false`, `--vanilla` или
    `--no-tools` / `FREEHAND_DISABLE_TOOLS=1` инструмент скрыт и вызов отклонён.
  - Явная политика при ветвлении и откате: копировать `todos.json` в **обоих** путях ветвления (`session.fork()` и
    Web/Desktop `Controller.branch()` в `control.py`); при `rewind` сохранять текущий `todos.json` без скрытого
    сброса (с заметкой в состоянии/UI, чтобы пользователь и агент видели актуальный план) и покрыть оба пути тестами.
  - **Восстановление после compaction:** `todos.json` сохраняется на диске и **непосредственно** передаётся в
    следующий model turn после compaction через краткий `PROMPT_NOTE` с актуальным снимком плана (чтобы тест через
    scripted provider детерминированно доказывал получение плана моделью на следующем ходе).

- [x] **2.3. События UI и тесты**
  - Пробросить `todos` в `control.py` / `server.py` (начальное состояние `hello` + инкрементальные SSE-события).
  - Покрыть `tests/test_todotool.py`: включённый дефолт и opt-out (`enabled: false`), CRUD/валидация, `--no-tools`,
    `fork`, персистентность при перезагрузке и сквозной сценарий через scripted provider, доказывающий, что ход
    модели после compaction получает актуальный план.

**Ограничения видимости плана между клиентами:**
- **Defer — R5-journal-cursor.** Если сразу после хода Web сессию занимает TUI, `Controller.mine()` может
  принять новую строку `user` за локальную до фиксации позиции чтения журнала. При смене Settings Web может
  временно показывать прежнюю видимость плана. Путь найден при чтении кода, частота и длительность неизвестны.
  Исправление общей атрибуции событий затрагивает очереди, фоновые задания и replay. Пересмотреть при устойчивом
  воспроизведении, заметной частоте, длительности или ущербе, либо в отдельной задаче курсора журнала.
- **Risk Accepted — повторное изменение Settings** между чтением настроек исполнителем и обработкой `user`
  наблюдателем может временно изменить видимость плана в Web. Точная синхронизация требует нового контракта
  журнала. Пересмотреть при подтверждённом ущербе или требовании немедленной межпроцессной согласованности.
  В обоих случаях сохранённый план и выполняемый ход модели остаются без изменений.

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

- [x] **3.5. Убрать спам-напоминания `[harness] The user hasn't heard from you in a while`** *(закрыто в `34938b8`, H6)*
  - В `src/freehand/runtime/progress.py` и `runtime/agent.py` реализованы пауза таймера на время выполнения
    инструментов и активных фоновых задач (`tool_work()` / `continuation()`), `REMINDER_COOLDOWN_S = 300` и
    жёсткий предел `MAX_REMINDERS = 3` без сброса счётчика в `observe()` при сохранении `progress.PROMPT`.
  - *(Опционально на будущее: если понадобится, вынести отключение инъекции `REMINDER` в отдельный флаг
    `silence_reminders`.)*

- [ ] **3.6. Мягкие уведомления харнесса о размере контекста для ручного compaction (`runtime/agent.py`)**
  - Начиная с **250k токенов** (или `min(250_000, int(0.6 * context_window))` для моделей с меньшим окном) и далее
    каждые **+100k токенов** (250k, 350k, 450k…) вставлять одноразовое мягкое `[harness]`-уведомление вида
    «контекст достиг X / Y токенов; при необходимости очисти `transcript.json` от отработанного мусора».
  - После успешного compaction счётчик порогов пересчитывается от нового размера контекста, чтобы не спамить на
    каждом ходе и не сжигать prompt cache на коротких сессиях; покрыть в `tests/test_compaction.py`.

- [ ] **3.7. Полная экономика команды — полировка H5 (`subagent_usage.py`, `agent.py`, `control.py`, `web/app.js`)**
  - *База уже в `dev` (`34938b8`, `e8ed663`):* `subagent_usage.py` (ledger), `meta.json` и сводка в `status_line`.
  - **Осталось закрыть 3 подтверждённых бага + UI-разбивку:**
    1. **Частично известная стоимость (`$X.XX+`) вместо `cost unknown`:** `self.cost_known &= usage["cost_known"]`
       сбрасывает сумму в `cost unknown` при первом же подписочном/неценённом субагенте (`Codex`, `Cursor`, `Kimi`),
       скрывая реальные `$` платных субагентов (например, `Freehand/Neon`). Добавить `subagents_priced_count` /
       `subagents_unpriced_count` и выводить `$X.XX+` при миксе priced/unpriced (и известные токены, когда
       `priced == 0`).
    2. **Суммирование всех `turn.completed` для `Codex`:** в `subagent_usage.py:91-96` сейчас `result = dict(...)`
       перезаписывает счётчик на каждом ходе, учитывая только последний turn — перевести на суммирование через
       `_sum(...)`.
    3. **Учёт `Dsh` / `Kimi` ACP и полей отчёта `AgentRelay` (`USAGE_*`):** поддержать чтение токенов/стоимости из
       ACP `stdout.txt` и fallback из структурированных полей отчёта `AgentRelay`, а также проверить `Freehand`
       JSONL `result.usage.cost_usd` при недоступном дочернем `meta.json`.
    4. **UI-разбивка:** показывать в composer/workbench отдельно стоимость корня, суммарную известную стоимость
       субагентов (`$X.XX+` / токены) и итог команды; покрыть в `tests/test_subagent.py`.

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

- [ ] **3.11. Встроенный инструмент безопасного checkpoint-сжатия `transcript.json` (`checkpointtool.py`)**
  - Избавить агента в длинных многомегакластерных сессиях от написания одноразовых `.py`-скриптов для ручной
    перезаписи `transcript.json`.
  - Включён по умолчанию (`"checkpoint_tool": {"enabled": true}`, opt-out `enabled: false` / `--vanilla`, stdlib
    Python 3.9+, не отменяет ручное редактирование): принимает `summary` и опционально `keep_recent_turns`, атомарно
    перезаписывает `transcript.json` через `atomicfile.py` с сохранением `_last_good`, 100% дословным сохранением
    всех `user_origins`, целостностью всех пар `tool_call`/`tool_result` (включая текущий вызов) и служебной меткой
    чекпоинта без маскировки под сообщение Архитектора.

- [ ] **3.12. Подсказка следующего промпта (Ghost-text в composer, как в Codex)**
  - Асинхронный запрос на быстрой дешёвой модели сразу после `turn_end` (включён по умолчанию при настроенной
    модели подсказок, opt-out `enabled: false`, с немедленной отменой при начале ввода и без блокировки интерфейса).
  - Отображение серым ghost-text прямо в поле ввода Web/Desktop (и при возможности в TUI), принятие нажатием
    `Tab` или `→`; офлайн-тесты через scripted provider.

- [ ] **3.13. Гибридный ETA и Watchdog зацикливания в GUI (`web/`, `control.py`)**
  - Расчёт прогресса и ориентировочного ETA по данным `todos.json` (Трек 2) + темпу закрытых шагов/субагентов.
  - Watchdog зацикливания: локальные эвристики повторяющихся раундов/ошибок + кнопка/триггер дешёвого read-only
    анализатора состояния сессии в Web/Desktop UI. Мягкий алерт оператору (в шапке/уведомлении) с объяснением
    причины, **без слепых авто-киллов и без необратимых блокировок**.

- [ ] **3.14. Включение форк-фич по умолчанию, режим `--vanilla` и паритет `Freehand`-субагентов с ACP**
  - Перевести дефолты уже реализованных форк-фич на **включено по умолчанию**:
    `bash_jobs: {"enabled": true, "auto_background": true}`, `subagent.auto_background: true`,
    `file_tools: {"enabled": true}` (`agent.py`, `bash_jobs.py`, `subagent.py`); обновить тесты контракта (или
    проверять выключенный режим явным `enabled: false`).
  - Добавить единый переключатель `--vanilla` (отключает форк-инструменты для чистого A/B сравнения с upstream
    FreeHand и отладки).
  - Актуализировать описание тула `subagent` в `subagent.py` (убрать устаревшее «только Dsh and Kimi», раз H10
    `RawProgress` / `no_progress` и `auto_background` уже работают для всех провайдеров) и поддержать `resume_id`
    после таймаута/прерывания для `Freehand`-субагентов (сессия уже сохраняется на диске).

- [ ] **3.15. Динамический `context_window`, кэш OpenRouter `/models` и наследование `model_options` (`session.py`)**
  - Починить кэширование `/models` в `~/.freehand/models.json` для `openai-chat` / OpenRouter (сейчас в кэше
    застревают только 13 моделей ChatGPT, из-за чего `deepseek/deepseek-v4.1-flash-1214` получает
    `context_window: None` и теряет превентивный fallback-compact у края окна); добавить мягкий fallback по
    суффиксу даты-версии (`-MMDD`) в `context_window()`.
  - При явном `--provider` без `--connection` в `session.new_config()` подтягивать `model_options` из единственного
    подходящего connection в `settings["connections"]` (дополняет `4.1`: сразу чинит `Leader` на `gpt-6.3-astra`,
    который сейчас падает на кэшированные `272k` вместо `420k` из профиля ChatGPT).

- [ ] **3.16. Инструменты чтения и поиска файлов (`read_file`, `grep`, `glob` в `file_tools`)**
  - Лёгкие stdlib-инструменты чтения диапазонов строк и поиска по дереву без холодного старта `pwsh`/`bash` на
    Windows и без раздувания контекста сырыми дампами; включены по умолчанию в `file_tools` (opt-out
    `enabled: false` / `--vanilla`), полностью блокируются в `--no-tools` / `FREEHAND_DISABLE_TOOLS=1`.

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

- [ ] **4.3. Советник как спецагент (`Advisor Special Agent` со встроенным Mixture-of-Agents и `<session_telemetry>`)**
  - Вывести Советника из обычных субагентов в выделенный **спецагент** с отдельным меню/панелью в Web/Desktop UI
    и единой точкой вызова для Техлида (вместо ручной сборки `models=[...]`).
  - **Системная инъекция `<session_telemetry>`:** автоматически подмешивать в запрос Советника достоверную
    телеметрию текущей сессии (локальное время, `run`/`session`, расход корня и субагентов, историю раундов
    `Verifier`, актуальный `todos.json`, сводку `git diff --stat`), избавляя от ручного пересказа.
  - **Встроенный Mixture-of-Agents (MoA) под капотом:** параллельный опрос настроенной панели кросс-семейных
    моделей (с учётом зоны `Standard` vs `[route: no-openai]`, защитой от 429 и запретом одиночного вердикта
    недоверенной модели без кворума), синтез кворума, строгий бюджет чтений и **quorum fast-return** (не ждать
    20 минут одного тормозящего панелиста, если кворум уже собран и истёк короткий grace-таймер).
  - *Связанная внешняя синхронизация (`G:\GitHub\AgentRelay`):* разделитель `\n\n` между `agent_message_chunk` при
    переходе через `tool_call`/`agent_thought_chunk` в Kimi/Dsh ACP, экспорт `USAGE_*` в отчёт и диагностика
    стартового обрыва DSH ACP (`ExitCode` + хвост `stderr`).

---

## Трек 5. Эксплуатация, 3-машинная топология, удалённый доступ и удалённый CI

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
    стабильности, стоимости, прогресс-таймаутов (H10 уже работает для всех провайдеров) и удобства транскриптов.

- [ ] **5.3. Целевая топология 3 машин (архитектурный ориентир после Треков 1–4)**
  - **ПК-1 (Win 11, 96 ГБ RAM):** главный Desktop/FreeHand-хост и рабочие репозитории.
  - **Linux VDS/BM:** запуск Google Antigravity + Claude-маршрутов + слепой `Noise_IK`-relay.
  - **ПК-2 (Win 11):** второй универсальный тёплый CI-слот и резервный исполнитель.
  - Все новые компоненты строятся поверх ядра FreeHand (MIT) строго без AGPL/GPL-зависимостей.

- [ ] **5.4. Пилот удалённого доступа: Paseo (Apache-2.0) / Happier (MIT)**
  - После завершения Треков 1–4 провести короткий пилот Paseo / Happier как референса удалённого веб/мобильного
    управления сессиями (оценка UX, reconnect, мобильных уведомлений и совместимости с FreeHand).

- [ ] **5.5. `ControlPlane API` + Оверлорд + `OptChat`**
  - Единый тонкий `ControlPlane API` поверх нескольких сессий/проектов FreeHand для централизованного мониторинга,
    супервизии и маршрутизации задач (слой Оверлорда и `OptChat`).

- [ ] **5.6. Слепой `Noise_IK`-relay (Linux VDS/BM) + тонкий Kotlin/Compose Android APK**
  - End-to-end шифрование `Noise_IK`: сервер-ретранслятор не имеет доступа к исходному коду, транскриптам,
    токенам и секретам.
  - Тонкий нативный Android-клиент (Kotlin/Compose) для просмотра статуса, коротких ответов и push-уведомлений о
    завершении хода, вопросах агента и срабатывании Watchdog (`3.13`).

- [ ] **5.7. Межкомпьютерный `AgentRelay` и удалённый тёплый CI (ПК-2 / Linux)**
  - Доставка рабочего дерева на удалённый CI-слот единой ~50-строчной git-delta механикой: локальный временный
    `GIT_INDEX_FILE` → `git write-tree` → `git commit-tree` → `git push` во временную ссылку `refs/ci/<run_id>`
    (без мутации рабочей ветки и без копирования `.env`/секретов).
  - На удалённом воркере: fetch `refs/ci/<run_id>` + `git checkout --force` + **`git clean -fd` (СТРОГО без `-x`)**,
    чтобы сохранять тёплые `.venv`, кэши mypy/ruff/pytest и сборочные артефакты.

- [ ] **5.8. Backlog по мере реальной боли (`G:\GitHub\TechleadBot\docs\DESIGN.md`)**
  - Переходить только при появлении измеримой боли в эксплуатации: очередь `Workspace Slots`, попроектный
    изолированный Chromium-профиль, выделенный `worker-shim.exe`.

- [ ] **5.9. Переименование форка в `Superhand` и A/B бенчмарк (`FreeHand vanilla` vs `Superhand`)**
  - Прогнать сравнительный A/B бенчмарк на 30–50 задачах (через готовую интеграцию `integrations/harbor.py` на
    дешёвой `DeepSeek 1214`): чистый `--vanilla` FreeHand (`bash` + `view_image`) против `Superhand` (`file_tools`
    с `read_file`/`grep`/`glob`, `bash_jobs`, `todo_tool`, `checkpointtool`) с замером pass rate, wall-time, числа
    ходов, пикового контекста и стоимости.
  - По готовности пакета инструментов оформить ребрендинг форка в `Superhand` (решить стратегию сохранения
    `upstream` merge или полного отпочкования).
