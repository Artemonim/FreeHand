# FreeHand Fork — TODO и дорожная карта

<!-- routing-audit: untagged items = standard; [route: no-openai] items bypass OpenAI/Codex -->

Рабочий план развития форка `Artemonim/FreeHand` (ветка `dev`, на базе `microsoft/FreeHand` + Windows-форк, с переходом на внутреннюю архитектуру **Superhand** начиная с **Трека 2 Reborn**; внешнее переименование CLI и директории данных — в `5.9`).

## Принципы и ограничения
- **Отпочкование с Трека 2 Reborn (политика `Superhand`):** до завершения Трека 2 действовала политика `additive-first` для дешёвого `git merge upstream/main` (формулировки про Python 3.9, TUI и opt-in в уже закрытых Треках 1–2 отражают состояние на момент их реализации). Начиная с **Трека 2 Reborn** проект осознанно отпочковывается от `upstream/main`: мы вырезаем неиспользуемые провайдеры, TUI, ACP-сервер, MCP и IDE-комбайн, переходим на **Python 3.12+** (при сохранении `src/freehand/runtime/` stdlib-only для автономного запуска в Harbor) и модульный **TypeScript + React + Vite** фронтенд; полезные патчи upstream переносятся точечно.
- **Целевая платформа и провайдеры:** главный приоритет — **Windows Desktop** (Electron сейчас, чистая граница `DesktopBridge` на будущее; Linux/macOS — не ломать по возможности, без приоритетных затрат) + чистый HTTP/SSE бэкенд с заделом под будущий **Android-клиент (`5.6`)** и `ControlPlane API` (`5.5`). Поддерживаем ровно **3 экосистемы моделей** через **2 чистых диалекта**: ChatGPT подписка (`openai-responses` + OAuth, плюс OpenAI Responses API), **OpenRouter** и **Kimi подписка** (`openai-chat` с встроенным профилем Kimi Coding `api.kimi.ai/coding/v1`, бесплатно покрывающий также локальные OpenAI-compatible серверы).
- **Self-hosting через worktree:** `G:\GitHub\FreeHand` (`dev`) — боевой editable-корень установленного `freehand`; разработка кода ведётся в согласованном оператором worktree (под `G:\GitHub\.worktrees\FreeHand\`), релиз в `dev` и `.\run.ps1 update` (`.\run.ps1` без аргументов = `update`; для диагностики использовать `.\run.ps1 status`) выполняет оператор, когда FreeHand свободен (подробнее — `AGENTS.md`).
- **Стандарты репозитория:** после `R.1` — **Python 3.12+** по всему коду (при сохранении `src/freehand/runtime/` stdlib-only и условного импорта `winprocess.py` под `os.name == "nt"`), начиная с `R.6` — модульный TypeScript UI с проверкой `tsc --noEmit` и `vitest`, `pyflakes` чистый, тесты офлайн с временным `FREEHAND_HOME`.
- **Модельный контракт (`AGENTS.md`):** любые изменения `tool_specs`, `prompt.md` / `_apply_prompt_notes` согласовываются явно и покрываются тестами (`tests/test_tool_descriptions.py`).
- **Включено по умолчанию (opt-out политика форка):** все автономные инструменты и режимы, которые мы вводим в форке (`bash_jobs`, `todo_tool`, `checkpoint_tool`, `file_tools`, `subagent.auto_background`), **включены по умолчанию** (`enabled: true` / `auto_background: true`), а отключаются через конфиг (`enabled: false`) или единый флаг `--vanilla` для A/B бенчмарков. Исключения — фичи, требующие внешней настройки или отправляющие дополнительные запросы модели (например, `subagent.enabled` остаётся `false` до настройки маршрутов/AgentRelay, а фоновые автоподсказки следующего сообщения требуют явного включения/модели); тесты выключенного режима передают явный `enabled: false`.
- **Лицензионная чистота:** ядро форка — **MIT** с обязательным сохранением `Copyright Microsoft Corporation` и актуального `THIRD_PARTY_NOTICES.md`; при интеграции сторонних библиотек/зависимостей (включая `web-ui/`) допустимы только пермиссивные лицензии (MIT, Apache-2.0, BSD) с проверкой транзитивных зависимостей; **паразитные копилефт-лицензии (AGPL / GPL) запрещены**.

## Уже выполнено в `dev` (до Трека 2 Reborn)
- [x] **Запуск Desktop вне caller job (`4f171f3`):** `build.ps1` запускает Desktop через Scheduled Task.
- [x] **Звуковые уведомления завершения хода (`9863808`):** отдельные записи `done` / `question` на конце хода.
- [x] **Харнесс H1–H4 (`a208a03`):** фикс `_fingerprint` Windows Python 3.13, не-git `workspace audit`, наследование `trust` для linked git worktree в `freehand -p`, exponential backoff + jitter на OpenRouter 429.
- [x] **Харнесс H5–H8, H10 (`34938b8`):** базовый `subagent_usage.py` ledger, фикс спама `progress_reminder` (пауза на tool/background jobs, cooldown 300s, cap `MAX_REMINDERS=3`), защита `run.ps1 update` от убийства активных сессий, стартовая диагностика/stagger DSH ACP, прогресс-ориентированный `idle_timeout_s` для всех провайдеров и `auto_background`.
- [x] **Чувство времени и AX (`e8ed663`, `81f47e2`, `6aac542`):** локальные часы `HH:MM`, `run` vs `session` и блок `subagents` в `status_line`; встроенный `view_image`, порядок изображений и модальности маршрута; реестр оригинальных сообщений пользователя `user_origins` и `prev request` в статус-строке.
- [x] **Полировка харнесса MC1–MC5 (`b0b154f`, `57a786b`, `bcb5dc4`, `c981b3c`, `6aa3c40`):** частичная стоимость субагентов (`$X.XX+`), суммирование Codex/ACP usage и UI-разбивка (`3.7`), встроенный `checkpoint` tool (`3.11`), включение форк-дефолтов + `--vanilla` + `resume_id` для Freehand-субагентов (`3.14`), скоупированный кэш `/models` и изоляция endpoint credentials (`3.15`), гейт DSML только для DeepSeek/не-прозы + наследование `manual_ttl` (MC5).
- [x] **Стабилизация переключения чатов, workdir и `request_extra` (`e52b6b7`, `419f246`, `d4e68ef`, `9d9de9e`):** отменяемое переключение чатов с chunked replay, pending `Work in` без затирания черновиков и наследование `request_extra` (`service_tier: "flex"`, `provider.only`) из уникально совпавшего `openai-chat` подключения.

---

## Трек 1. Фоновые `bash`-процессы (opt-in auto-background как в Cursor + `bash_jobs`)

**Цель:** перестать терять долгие живые команды (CI, тестовые наборы, сборки) из-за жёсткого wall-clock kill в `bash`, переводя их в фоновый job с контролем прогресса и явной отменой — по аналогии с `subagent_jobs`.

**Граница модели угроз:** FreeHand — локальный single-user CLI/Desktop/Web инструмент; локальный злоумышленник с правами того же OS-пользователя (hardlink/symlink-подмена файлов сессии/конфига/логов, локальные FS TOCTOU-гонки) — вне модели угроз. В модели: валидация `(session_id, job_id)` на Web/REST `tail`/`cancel`, согласованность session lease между TUI/Web/CLI и нетронутый дефолт `bash_jobs.enabled = false` (см. `AGENTS.md`, Threat-model boundary).

- [x] **1.1. Менеджер фоновых `bash`-джобов (`src/freehand/runtime/bash_jobs.py`, stdlib Python 3.9+)**
  - Хранить потоковый лог в `<session>/bash_jobs/<job_id>/output.log` (объединённый stdout+stderr, как сейчас в `agent.py`/`winprocess.py`) и метаданные в `meta.json` через `atomicfile.py`.
  - Две явные ветки управления деревом процессов: на Windows (`os.name == "nt"`) — `winprocess.py` (Job Object / `WindowsBashProcess`), на POSIX — `subprocess.Popen(..., start_new_session=True)` + `os.killpg` (как в `agent.py`). Никакого безусловного импорта `winprocess` на POSIX.
  - Передача владения process/job handles, открытым логом и временными скриптами менеджеру **до** выхода из `finally` / `ExitStack` синхронного `tool_bash`, чтобы `cancel` оставался детерминированным на Windows и POSIX.
  - Различать живой прогресс (поступление байтов в `output.log`) и тишину (`idle_timeout_s`); ограничить размер хвоста вывода в байтах/строках.

- [x] **1.2. Opt-in конфиг, перевод в фон и инструмент `bash_jobs` (`runtime/agent.py`, `providers.py`, `session.py`)**
  - Добавить opt-in настройку `"bash_jobs": {"enabled": false, "auto_background": false}` в `agent.DEFAULT_CONFIG`, `session.USER_SETTINGS` / валидацию в `session.read_settings()`, `load_config` / `_refresh_optional_tools` и `docs/config.md`:
    - при `enabled: false` (дефолт) схема `bash` и поведение kill-on-timeout не меняются ни на байт (сохраняя `tests/test_tool_descriptions.py`, `tests/test_runtime.py::test_bash_timeout_kills_process_group`, `tests/test_windows_headless.py`, `tests/test_windows_command_shells.py`);
    - при `enabled: true` становятся доступны `background=true` на `bash` (включая Windows-оболочки `powershell`/ `cmd`, разделяющие `tool_bash`), парный инструмент `bash_jobs` и при `auto_background: true` — автоматический перевод в фон по достижении `timeout_s` без убийства процесса.
  - При переходе в фон вернуть `status: "running_in_background"`, `job_id`, путь к `output.log`, длительность и ограниченный хвост вывода.
  - Инструмент `bash_jobs` (`action: status | wait | tail | cancel`, `job_ids`, `wait_for: all | any`, `timeout_s`, `idle_timeout_s`, `tail_lines`):
    - различать общий `timeout_s` и `idle_timeout_s` тишины вывода (при `idle_timeout_s` процесс остаётся живым);
    - явная семантика просмотра (`status`/`tail`) vs подтверждённой доставки результата (`wait` + pending-индекс как в `subagent_jobs.py`: без повторной доставки и без самостоятельных вызовов модели);
    - `cancel` детерминированно завершает дерево процессов.
  - Согласовать модельный контракт: `tool_specs`, `providers.py` (`strict: False` для опциональных полей), `REQUIRED_ARGS`, `_run_tool`, условный `_apply_prompt_notes`; в `--no-tools` / `FREEHAND_DISABLE_TOOLS=1` оба инструмента отключены.

- [x] **1.3. Жизненный цикл сессии, Web API и тесты**
  - Удерживать session lease на каждый живой `bash_job`; интегрировать с `Hub.busy()`, `Controller.interrupt/close`, `ui.py` (TUI), `server.py`, `rewind`/`fork`, headless `freehand -p` / `--resume`, `hooks` и аудитом пересекающихся операций (аналоги `active`/`drain`/`deliver` из `subagent_jobs`).
  - Web API (`control.py`, `server.py`): начальный snapshot активных и недавних `bash_jobs` в `Controller.state`/ `hello` + SSE-события с resync (`jobs_after`/`jobs_resync`) + REST endpoints `tail`/`cancel` строго с проверкой `(session_id, job_id)` текущей сессии (без произвольных путей файлов). Обновить `docs/web-ui.md`, `docs/workbench.md`.
  - Покрыть `tests/test_bash_jobs.py` и `tests/test_tool_descriptions.py`: выключенный дефолт, `background=true`, `auto_background=true`, `status`/`wait(any|all)`/`tail`/`cancel`, `idle_timeout_s` без убийства, cleanup дерева процессов (Windows `bash`/`powershell`/`cmd` + POSIX), Ctrl+C / shutdown / reload / `Last-Event-ID` / resume / `Hub.busy()` через реальные `freehand -p` и `freehand web`.

---

## Трек 2. `TODO`-tool (`todos.json` — направляющая сессии и прогресс в UI)

**Цель:** дать агенту (особенно в длинных сессиях DeepSeek-Техлида) устойчивый план работы, который переживает сжатие `transcript.json`, а оператору — наглядный прогресс текущей сессии.

**Инварианты Трека 2:**
- Источник истины — `todos.json` конкретной сессии под существующей арендой (модель local single-user из `AGENTS.md`). Обновление проверяется целиком до атомарной записи; UI получает только сохранённое состояние. Ветки независимы.
- Включённый `todo` передаёт непустой план как данные в одном ограниченном снимке в конце основного промпта перед каждым обычным запросом модели, включая первый после compaction, checkpoint, rewind или перезапуска. Снимок не накапливается в истории и исчезает при очистке или отключении инструмента.
- Settings и компактный индикатор прогресса Web/Desktop работают без отдельной вкладки. Список задач во вкладке Agents относится к Треку 3.

- [x] **2.1. Модуль `src/freehand/runtime/todotool.py` (stdlib Python 3.9+)**
  - Хранение списка задач сессии в `<session>/todos.json` через `atomicfile.py`.
  - Строгая схема пункта: `id`, `title`, `status` (`pending | in_progress | completed | blocked`), опционально `note` / `blocked_reason`; явные операции (`read`/`list`, `replace`/`upsert`, `clear`), лимиты размера и отклонение невалидных обновлений без порчи сохранённого файла.

- [x] **2.2. Подключение инструмента, настройки и восстановление после сжатия**
  - Настройка `"todo_tool": {"enabled": true}` (**включено по умолчанию**, opt-out `enabled: false` / `--vanilla`) во всех швах: `agent.DEFAULT_CONFIG`, `session.USER_SETTINGS`, валидация в `session.read_settings()`, `load_config`/`_refresh_optional_tools`, `tool_specs`, `providers.py` (`strict: False`), `REQUIRED_ARGS`, `_run_tool`, `_apply_prompt_notes`, `docs/config.md` и Settings Web UI. При `enabled: false`, `--vanilla` или `--no-tools` / `FREEHAND_DISABLE_TOOLS=1` инструмент скрыт и вызов отклонён.
  - Явная политика при ветвлении и откате: копировать `todos.json` в **обоих** путях ветвления (`session.fork()` и Web/Desktop `Controller.branch()` в `control.py`); при `rewind` сохранять текущий `todos.json` без скрытого сброса (с заметкой в состоянии/UI, чтобы пользователь и агент видели актуальный план) и покрыть оба пути тестами.
  - **Восстановление после compaction:** `todos.json` сохраняется на диске и **непосредственно** передаётся в следующий model turn после compaction через краткий `PROMPT_NOTE` с актуальным снимком плана (чтобы тест через scripted provider детерминированно доказывал получение плана моделью на следующем ходе).

- [x] **2.3. События UI и тесты**
  - Пробросить `todos` в `control.py` / `server.py` (начальное состояние `hello` + инкрементальные SSE-события).
  - Покрыть `tests/test_todotool.py`: включённый дефолт и opt-out (`enabled: false`), CRUD/валидация, `--no-tools`, `fork`, персистентность при перезагрузке и сквозной сценарий через scripted provider, доказывающий, что ход модели после compaction получает актуальный план.

**Ограничения видимости плана между клиентами:**
- **Defer — R5-journal-cursor.** Если сразу после хода Web сессию занимает TUI, `Controller.mine()` может принять новую строку `user` за локальную до фиксации позиции чтения журнала. При смене Settings Web может временно показывать прежнюю видимость плана. Путь найден при чтении кода, частота и длительность неизвестны. Исправление общей атрибуции событий затрагивает очереди, фоновые задания и replay. Пересмотреть при устойчивом воспроизведении, заметной частоте, длительности или ущербе, либо в отдельной задаче курсора журнала.
- **Risk Accepted — повторное изменение Settings** между чтением настроек исполнителем и обработкой `user` наблюдателем может временно изменить видимость плана в Web. Точная синхронизация требует нового контракта журнала. Пересмотреть при подтверждённом ущербе или требовании немедленной межпроцессной согласованности. В обоих случаях сохранённый план и выполняемый ход модели остаются без изменений.

---

## Трек 2 Reborn — Отпочкование в `Superhand`: глубокая очистка, единая архитектура и модульный UI

**Цель:** превратить форк из «наслоения над чужим upstream» в чистую, простую в развитии платформу: вырезать неиспользуемый балласт (лишние провайдеры, TUI, ACP-сервер, MCP, IDE-комбайн, нативное меню Windows и кнопки в правом верхнем углу чата), сделать `connections` единым источником правды для чатов и субагентов со сменой подключения внутри диалога, закрыть системные баги харнесса и перевести UI с 8.6k-строчного монолита `app.js` на модульный **TypeScript + React + Vite** до старта крупных UI-фич Трека 3.

**Неприкосновенные инварианты Трека 2 Reborn:**
- **Совместимость живой эксплуатации:** на всём протяжении Трека 2 Reborn сохраняются путь данных `~/.freehand` (`FREEHAND_HOME`), CLI-команда `freehand` (включая headless `freehand -p` / `--resume` / `login` / `web` / `daemon` и контракт `AgentRelay`) и открываемость/экспорт всех существующих сессий на диске (включая legacy сессии удалённых провайдеров); внешнее переименование бинарника/папки в `superhand` отложено до `5.9`.
- **Никаких потерь нужных возможностей:** полностью сохраняются все runtime-инструменты (`bash`, `bash_jobs`, `subagent`, `subagent_jobs`, `file_tools`, `view_image`, `todo_tool`, `checkpoint_tool`), `--vanilla` и `integrations/harbor.py` (stdlib-only `runtime/` для A/B бенчмарка `5.9`), `prompt_cache`/`keepalive` (включая OpenRouter Anthropic cache breakpoints), `user_origins`, `snapshots` (undo/rewind), `export`, `hooks`, `usercommands`, `suggestions`, звуковые уведомления (`notify_sound.py`), системный трей, кнопка ветки/worktree в composer, индикатор квоты/лимитов подписки, управление подключениями, `Activity`, серверное хранение черновиков/Desktop recovery (`workbench.sqlite3`), и все не-IDE страницы Settings (включая `Skills`, `Usage`, `Workspaces`, `Trash`, `About`).
- **Модель угроз:** локальный single-user Desktop/Web/CLI инструмент (та же граница из `AGENTS.md`); локальный same-OS-user злоумышленник вне модели. В модели: изоляция credentials/API-ключей по endpoint (`test_key_stays_with_its_service.py`), валидация session/job IDs на REST/SSE API, сохранение fail-closed целостности workspace audit и атомарная идемпотентная миграция `config.json` с резервной копией.
- **Порядок мегакластеров:** каждый этап `R.1`–`R.8` — отдельный проверяемый и зелёный коммит в worktree (полный рабочий Web/Desktop/CI после каждого этапа — ничего не удаляется раньше переноса всех его потребителей и путей сборки).

- [x] **R.1. Фиксация новой политики, Python 3.12+, Harbor-контракт и чистка локального/GitHub CI**
  - Обновить `AGENTS.md` и `README.md`: снять ограничение `additive-first` / «preserve `upstream/main` mergeability», поднять требование Python до **3.12+** (при сохранении `src/freehand/runtime/` **stdlib-only** для автономного копирования в Harbor), зафиксировать новую целевую архитектуру (3 экосистемы, 2 диалекта, модульный TS UI с `R.6`).
  - Обновить `pyproject.toml` (`requires-python = ">=3.12"`), перегенерировать `uv.lock` (`uv lock`), и синхронно обновить **оба** CI-контура:
    - GitHub CI: `.github/workflows/ci.yml`, `.github/scripts/ci.py`, `tests/test_ci.py`, `tests/test_release_workflows.py` (убрать Python 3.10 матрицу и `runtime-python39`, заменить на автономную stdlib-проверку `runtime/` на Python 3.12+);
    - Локальный CI и сборка: `tools/ci/build.py`, `tools/ci/build.ps1`, `tools/ci/inputs.py`, `build.ps1`, `tests/test_local_ci.py` (убрать стадию и поиск `runtime-python39` / `>=3.9`).
  - **Harbor Python 3.12 контракт:** обновить bootstrap в `src/freehand/integrations/harbor.py` и `src/freehand/runtime/run.sh`: проверять версию системного `python3 >= (3, 12)`, а при более старом системном Python — ставить `python3.12` (или standalone 3.12 через `uv`) и запускать `src/agent.py` именно найденным интерпретатором ≥3.12 (с тестом на образе со старым системным `python3`), не ломая A/B бенчмарк `5.9`.
  - Сохранить в `LICENSE` и заголовках пакета MIT и `Copyright Microsoft Corporation`.

- [x] **R.2. Очистка провайдеров до 2 чистых диалектов (`Responses` + `Chat`), Kimi Coding и совместимость legacy-сессий**
  - **Выпилить сетевые транспорты и обвязку ненужных провайдеров:** `providers.Anthropic`, `anthropic_client`, `providers.Copilot`, `copilot_bridge.py`, `runtime/copilot.py`, роутинг/auth/UI-визарды AWS Bedrock, Google Vertex, Azure, Google sign-in (`auth.py`) и механизм `gateway` (`docs/gateway.md`, `session.gateway()`, `CONNECTION_SETTINGS.gateway`); синхронно почистить `session.SERVICES`/`DEFAULT_MODELS`, `cli.py`, `connections.py`, `cache_service.py`, `workbench.py`, `web/workbench.js`, `pyproject.toml`/`uv.lock`, `desktop/scripts/bundle-cli.js` (`--collect-all anthropic`), `.github/workflows/nightly-live.yml` (убрать удалённые `anthropic`/`gemini`/`deepseek` и перевести live-smoke на поддерживаемые экосистемы или удалить workflow) и соответствующие тесты (`test_copilot*`, `test_anthropic*`, `test_gateway*`).
  - **Сохранить OpenRouter cache breakpoints и стабильность digest `prompt_cache.route_key`:** при удалении прямого `providers.Anthropic` и `gateway` сохранить OpenRouter-хелпер `_chat_mark_anthropic_cache` (`providers.py:940–952, 1469–1470`), Chat-ветку keepalive (`keepalive_request.py:129–145`, где `wire` уже несёт `cache_control`) и стабильность digest `prompt_cache.route_key` (`prompt_cache.py:132–135`, где участвуют компоненты `gateway` и `providers.deployment` — сохранить пустые компоненты или мигрировать ключи уже в `R.2` с тестом эквивалентности TTL); удалить прямые Anthropic-ветки `_pin_anthropic_breakpoint` (`keepalive_request.py:30–46, 117–128, 149–150, 202–203`) и `cache_service.py:258–259`.
  - **Совместимость существующих legacy-сессий и профилей (без потери данных):** отделить минимальные read-only декодеры/конвертеры legacy-транскриптов (`anthropic`/`copilot`) от удалённых сетевых транспортов, чтобы старые сессии на диске продолжали открываться на просмотр и экспорт (`Agent.start()`/`Controller` не падают с `unknown provider`), а для продолжения диалога предлагали явный выбор поддерживаемого подключения (без молчаливой подстановки чужих credentials/endpoint; старые `anthropic`/`copilot`/`gateway`-профили в `config.json` не ломают запуск и Settings, с явным предупреждением или конвертацией `gateway` в обычное `openai-chat` подключение).
  - **Оставить ровно 2 чистых диалекта в `runtime/providers.py` + 3 встроенных экосистемы:**
    1. `Responses` (`openai-responses`) — ChatGPT подписка (OAuth `auth.py`) и OpenAI Responses API;
    2. `Chat` (`openai-chat`) — **OpenRouter** (`service_tier`, `request_extra`, `provider.only`, `prompt_cache` manual TTL, DSML-гейт только для DeepSeek/не-прозы), встроенный профиль **Kimi Coding / подписка** (`https://api.kimi.ai/coding/v1`, отдельный env/ключ без смешивания с `MOONSHOT_API_KEY`, проверка реального идентификатора модели `k3.1-pro` vs `kimi-k3.1-pro` через CLI/Desktop), а также любые локальные OpenAI-compatible серверы.
  - Сохранить прямой конвертер `responses_to_chat` / `chat_to_responses` для переключения диалекта в диалоге (`R.4`).
  - Заменить 53k-строчный `src/freehand/model-metadata.json` на компактный fallback-справочник наших 3 экосистем поверх живого кэша `/models` (`3.15`), синхронно обновив `scripts/model-metadata.py`, `THIRD_PARTY_NOTICES.md` и `tests/test_model_metadata.py`.
  - **Решение реализации R.2 (не замена требований):** legacy-источник остаётся доступным для чтения и экспорта. Явный выбор поддерживаемого подключения создаёт связанную с ним новую сессию: копия истории занимает место, зато отказ при конверсии не повреждает оригинал. Не наследовать маршрут, ключи и активные задания; не менять глобальный default. Старые профили, включая `gateway`, сохраняются с предупреждением без автоконвертации. Для обычных маршрутов сохранить в восьмикомпонентном ключе TTL `""` и `str(model or "")` вместо gateway и deployment. Для Kimi Coding использовать [официальный ID](https://www.kimi.com/code/docs/en/kimi-code/models.html) `k3.1-pro` (обязательный thinking).
  - **Вложения при продолжении (R2-C01):** только в журнале новой копии перед `fork` фиксируется граница унаследованных файлов. Старые события и новые загрузки используют раздельные наборы файлов до фильтрации rewind; история и HTML-экспорт используют одну привязку. Если часть исходных файлов отсутствует и нет привязки к сообщениям, остаётся прежний порядок внутри старого набора. Точное восстановление таких связей отложено до появления надёжного источника соответствий.
  - **Автозаголовки на обоих диалектах (согласовано с Архитектором):** только служебный вызов получает ровно `TITLE_PROMPT` без примесей и без доступных инструментов; результат — одна строка текста. Настройки процесса, обычный агент и его промпт не меняются.

- [x] **Дополнение Архитектора после R.2 — полный пользовательский ввод и выбор модели заголовков**
  - Передавать весь текст первого отправленного сообщения пользователя без скрытого контекста проекта и развёртки инструкций; сохранить прежний фрагмент первого ответа (до 1000 символов). Ручное имя имеет приоритет. Не обрезать ввод молча и не менять провайдера при отказе.
  - В настройках по умолчанию «Текущая» (модель и маршрут самой сессии); фиксированный выбор — `connection_id` и ID модели, в том числе вводимый вручную. Показать, какие данные передаются выбранному сервису. Не дублировать ключи, не менять default или сессию. При недоступности профиля явно отразить это в настройках и пропустить запрос. Сохранить `session_titles: off` и этот выбор при последующих переносах `connections` и UI.
  - **Границы данных и конкуренции:** полный видимый ввод включает встроенный текст файлов и локальные пути, но не отдельные изображения. Контекст `!command` и очередь не считаются первым вопросом; повторное открытие не пересылает прежний обмен. Включение и сохранение модели сверяют один снимок включённости и назначения; конфликт возвращает `409` с обновлением формы без повтора. Выключение безусловно, недоступный профиль можно заменить. Ручное имя и флаги сессии не должны затирать друг друга.

- [x] **Дополнение Архитектора — headless-тесты и контроль окон в Windows CI**
  - Прямой pytest, агенты, локальный и GitHub CI, Desktop smoke: без видимых окон и диалогов, в том числе при отказе. Для Ctrl+C остаётся настоящая скрытая консоль. Контракт и границы детектора — в `AGENTS.md`. Сохранять при переносах R.3, R.6 и R.7.
  - **Контроль Windows Web (Defer до повтора или R.5):** однажды при первом ходе `test_windows_foreground_web_starts_real_turns` получил 500 от `GET /api/sessions/{id}`. Отдельные повторы прошли; тело ошибки не сохранилось. Нет оснований менять обработчик или добавлять ретраи наугад. При повторе снять класс исключения и фазу без URL, токена и пути. Не смешивать с таймаутом записи черновика.
  - **Флаки TUI (до R.3):** единичные сбои ожидания завершения возобновлённого CLI в `test_windows_native_console_runs_and_resumes_a_session` и чтения ещё пустого списка вопросов в `test_terminal_theme`. Повторы прошли. Не ослаблять проверки и не наращивать обвязку над удаляемым REPL; при повторении до удаления исследовать синхронизацию. Сохранить проверки headless resume и реального Ctrl+C независимо от REPL.

- [x] **Дополнение Архитектора — отзывчивость при медленном локальном сервисе**
  - На вкладку не более одного фонового `GET /api/state` одновременно. Пока запрос идёт, пропускать тики таймера, события объединять в одно обновление с актуальными параметрами. Ограничивать ожидание фонового запроса и возобновлять опрос после ошибки. Навигация и явные действия не ждут; поздний ответ не меняет выбранный чат. Перенести этот контракт в `R.6`.
  - При зависшем запросе старой папки обновление списка по событию может ждать его отмены (45 с); переход в другую папку и отправка сообщения не ждут. Не прерывать каждый запрос при смене чата: это может снова накопить работу на сервере. Пересмотреть при подтверждённой задержке списка после перехода.
  - Не менять сохранение черновиков, предупреждение о таймауте записи (15 с), повтор через 5 с и Desktop recovery. **Defer:** накопление запросов подтверждено по коду, но причина таймаута `POST /api/workbench/state` и связь с нагрузкой другого проекта не установлены. Не менять `Hub.overview` и SQLite без замеров. При повторе после обновления сопоставить длительности ожидания соединения, обработки обзора и записи, без содержимого чатов, путей и ключей.

- [ ] **R.3. Очистка от TUI, ACP-сервера и MCP + выделение общего ядра (без поломки legacy UI до `R.6`)**
  - **Этап 3a — выделение общих Python-модулей до любых удалений:**
    - **сохранить `workbench_state.py`** под нейтральным именем `ui_state.py` (ревизионный SQLite-мердж черновиков, настроек и Desktop write-ahead recovery `desktop/recovery.js`, с полной совместимостью текущей `workbench.sqlite3` и API `/api/ui-state` + совместимым маршрутом `/api/workbench/state` и `/api/workbench/bootstrap.js` до `R.6`);
    - вынести общие текстовые/model/usage/history/rewind-хелперы из `ui.py` (используемые `control.py`, `server.py`, `cache_service.py`, `connections.py`, `export.py`, `session.py`) в отдельный stdlib-модуль (`textutil.py` / `model_catalog.py`), отделить `inputs.stop_shell` / `inputs.run_shell` (используемые `control.py`) от `prompt_toolkit` и убрать `rich`-зависимости из `style.py`/`brand.py`;
    - выделить компактный stdlib-вывод для headless `freehand -p` (сохранив 100% вывод/JSONL/exit codes для `AgentRelay` и субагентов `provider: "Freehand"`), явно задав поведение `freehand` без аргументов и `--resume` без `-p` (запуск `web` или явная диагностика вместо удалённого TUI REPL);
    - объявить **`markdown-it-py` прямой runtime-зависимостью** в `pyproject.toml` (MIT; сейчас приходит только транзитивно через `rich`, но напрямую нужен `export.py:991–993` для HTML-экспорта) и проверить HTML-экспорт в изолированном production-окружении без dev-инструментов.
  - **Этап 3b — удаление TUI, ACP-сервера и MCP (IDE-backend и `web/workbench.js`/`panels.js` остаются нетронутыми до атомарной замены в `R.6`):**
    - *Причина границы:* legacy `panels.js` (`Promise.all([git-summary, scripts])` → `branchChip`) и `workbench.js` (страницы Settings) прямо зависят от `/api/workbench/*`; сохранение IDE-backend нетронутым до `R.6` гарантирует 100% зелёные `branchChip`, Settings и 20+ браузерных тестов на этапах `R.3`–`R.5`;
    - удалить интерактивный TUI (`tui.py`, `meter.py`, `terminal_theme.py`, интерактивный REPL в `ui.py` включая `TerminalTheme`), убрать `prompt_toolkit` и `rich` из runtime-зависимостей `pyproject.toml` (перегенерировав `uv.lock`) и убрать `--collect-all prompt_toolkit`, `--collect-all rich` в `desktop/scripts/bundle-cli.js`;
    - удалить `acp.py`, `acp_mcp.py` (ACP-сервер FreeHand; внешний запуск Kimi/Dsh ACP через `AgentRelay` не затрагивается), `mcp.py`, `mcp_windows.py`, интеграцию `mcp` в `session.py`, ветки `__acp_mcp__`/`-m freehand mcp` в `desktop/bundle_entry.py` и вкладку «MCP servers» из legacy Settings;
    - синхронно обновить CI и тесты (учитывая, что GitHub CI ставит `--extra dev` без `--group ci`/`pip-audit`): `.github/workflows/ci.yml`, `tools/ci/build.py` (включая удаление `test_terminal_theme` на `:59`), `tests/test_ci.py`, `tests/test_packaging.py`, `tests/test_windows_desktop.py` (убрать MCP-шаг, сохранив terminal smoke до `R.6`), перенести общий helper `wait_until` из `tests/repl_driver.py` (используется в 39 тестах) до удаления `repl_driver.py` и удалить/адаптировать все TUI/ACP/MCP/`rich`-тесты (`test_acp*`, `test_mcp*`, `test_tui*`, `test_meter.py`, `test_terminal.py`, `test_terminal_theme.py`, `test_wrap.py`, `test_terminal_safety.py`, `test_ux_matrix.py`, а также `prompt_toolkit`/`rich`/`ui.Interactive`/`Driver`/ `tui`-места в `test_interactive.py`, `test_inputs.py`, `test_fullscreen.py`, `test_failures.py`, `test_pricing_display.py`, `test_bash_jobs.py`, `test_stop_under_lock.py`, `test_subagent.py`, `test_context_window.py`, `test_model_discovery.py`, `test_view_image.py`, `test_filetools.py`, `test_usercommands.py`, `test_setup.py`, `test_snapshots.py`, `test_providers.py`, `test_saved_model_lists.py`, `test_trust.py`, `test_snapshot_repository_terminal.py`).

- [ ] **R.4. Единый источник правды `connections`, CLI `--connection` + `AgentRelay` и смена подключения в диалоге**
  - **Единая схема `connections` и безопасная миграция `config.json`:**
    - **Перенесено из R.2:** при переходе между поддерживаемыми провайдерами через `switch_provider` на заполненном каталоге проверить соблюдение лимита в 100 профилей и отсутствие потери данных при отказе (существующий путь допускает 101-й профиль).
    - сохранить фактическую вложенную структуру `connections[id] = {"name", "config", "models"?}` (`connections.py:45–58, 278`), где `config` является единственным источником правды для полей профиля (`provider`, `auth`, `api_base`, `api_key_env`, `model`, `reasoning_effort`, `context_window`, `max_output_tokens`, `service_tier`, `request_extra`, `model_options`; удалённый в `R.2` `gateway` исключён); `active_connection` задаёт профиль по умолчанию для новых сессий;
    - глобальный блок `prompt_cache` (`profiles`/`keepalive`, `session.py:262–284`, `agent.py:2304–2314`) сохраняет фактическую адресацию `model` / `route:<sha256>:<model>` (`prompt_cache.py:111–136`) и sibling/fallback-семантику без потери существующих профилей TTL при миграции (при удалении `gateway` сохранить стабильность digest `prompt_cache.route_key` через пустой компонент или детерминированно мигрировать существующие `route:<sha256>` ключи; покрыть тестом эквивалентности резолва TTL до/после);
    - одноразовая идемпотентная миграция `~/.freehand/config.json` при старте под `session._settings_lock()` с маркером версии схемы и бэкапом `config.json.pre-reborn.bak` (не перезаписывать существующий бэкап, корректно обрабатывать повреждённый файл, повторный запуск и отказ записи); перевести **все** readers/writers (`new_config`, `save_setting`, `sync_connection`, `connections.materialize/activate/switch_provider/mutate`, `save_session_setting`, `save_prompt_cache_profiles`, `save_keepalive_options`, `server.py` settings endpoints и `advanced`) на единую схему без плоских дублей на верхнем уровне;
    - **независимость существующих сессий:** при создании сессии `session.create()` (`session.py:915–938`) записывает собственный resolved snapshot + `connection_id` в `<session>/config.json`, и при повторном открытии/resume `Agent` читает собственный `config.json` сессии — редактирование или удаление профиля в `connections` не ломает старые сессии (`tests/test_connections.py`).
  - **Прямая привязка субагентов к `connection` (полный технический объём бывшего `4.1`):**
    - добавить new-only CLI-флаг `--connection <id-or-name>` (и опц. `--auth`) в `cli.py::VALUE_OPTIONS` (`first_message`), список `bound` для resumed-сессий и `runtime/subagent.py::_FREEHAND_NEW_ONLY` (удаление пары при `resume_id`):
      - разрешение строго **id-first, затем уникального имени профиля**; неизвестный ID или неуникальное имя → явная ошибка;
      - применение профиля на копии settings через `connections.py` **без изменения глобального `active_connection`**, с переносом `auth`, `provider`, `api_base`, `connection_id`, `request_extra`, `model_options` (включая `context_window`);
      - явные CLI-флаги (`--model`, `--effort`, `--provider`, `--api-base`, опц. `--auth`) имеют приоритет поверх профиля с обязательной валидацией итогового маршрута (`auth=chatgpt` **только** на официальном Responses endpoint — закрыть обход через `plan_signs()`) и запретом неявного наследования `api_key_env` при смене `--api-base` (`tests/test_key_stays_with_its_service.py`);
    - поддержать поле `connection` в `subagent.models.<alias>`, добавить его в `session.SUBAGENT_ROUTE_FIELDS` и редактор карточек в Web Settings (сохраняя обратную совместимость со старыми `provider_args`), обновить `docs/usage.md` и `docs/subagents.md`;
    - синхронизировать `G:\GitHub\AgentRelay` (в его worktree `dev` → `main` по правилам `AgentRelay/AGENTS.md`): `Get-FreehandOptions`, comment-based help, `README.md`, `AGENTS.md` и `tests/Invoke-Agent.Freehand.Tests.ps1` (принятие new-only, отказ на `-Resume`, отсутствие `--connection` в `RESUME_HINT`, typed provider args);
    - **обязательные тесты:** реальный CLI new/resume с другим активным профилем, positional prompt после `--connection`, проверка `auth` + `context_window`, отсутствие мутации глобального default, ошибка на неизвестный ID / неуникальное имя, валидация `chatgpt` + endpoint, запрет утечки `api_key_env` при `--api-base`, срез new-only флагов на `resume_id`.
  - **Смена `connection` прямо в открытом диалоге (без мутации глобального default):**
    - на бэкенде добавить явную session-scoped операцию переключения `{connection_id, model, reasoning_effort}` в `Controller.configure()` / `_configure_idle()` (при `busy` — атомарно откладывать весь route-пакет в `pending` и применять через `apply_pending()` между ходами под lease) → `agent._switch_api_locked()` + `providers.convert(items, src, dst)`, останавливая stale `suggestions`/переконфигурируя `keepalive`, сохраняя новый resolved snapshot в `<session>/config.json` и **не изменяя глобальный `active_connection`**;
    - гарантировать сохранение пользовательских сообщений, ответов, изображений, результатов инструментов и согласованности истории (при смене диалекта `openai-responses ↔ openai-chat` provider-specific reasoning явно отбрасывается с уведомлением, как в `agent.py:1678–1707`);
    - в UI-пикере моделей (сначала в legacy `app.js`, затем нативно в `R.6`): показывать модели всех настроенных подключений в открытой сессии и вызывать session-scoped endpoint (не глобальный `activate` из `chooseConnectionModel` и не запись глобального `model` через `save_session_setting`!). Покрыть тестами переключение ChatGPT ↔ OpenRouter ↔ Kimi, одинаковую модель на разных endpoints, `busy`→`pending`, перезапуск и rollback.

- [ ] **R.5. Декомпозиция бэкенда, чистый multi-session REST/SSE API и фикс багов харнесса**
  [mixed: split by routing tag]
  - **Декомпозиция backend-монолитов по SRP:** разбить `runtime/agent.py` (3.5kL), `runtime/subagent.py` (3.2kL), `control.py` (1.7kL), `server.py` (1.6kL) и `session.py` (1.7kL) на компактные модули с ясными границами (`runtime/loop.py`, `runtime/tools_registry.py`, `runtime/subagent_audit.py`, `api/http.py`, `api/sse.py`, `sessions/store.py`), сохраняя автономность и stdlib-only статус `src/freehand/runtime/`.
  - **Типизированный REST + multi-session SSE контракт (фундамент для `R.6`, Multi-Pane `3.9`, Android `5.6` и `ControlPlane API` `5.5`):** зафиксировать стабильные JSON-схемы `overview`, `session state`, `timeline`, `connections`, `todos`, `jobs`, `usage` и добавить серверный мультиплексированный SSE-поток подписки на несколько сессий с явным `session_id` в каждом событии, независимыми курсорами `(event_cursor, jobs_cursor)` для resync без сброса соседних колонок и проверкой авторизации/tickets.
  - **Доставка полного итогового отчёта субагента без усечения и без промежуточного чата (`subagent.py`, `subagent_jobs.py`, `AgentRelay`):**
    - на всех путях доставки (foreground, параллельный fan-out `models=[...]`, `subagent_jobs(wait)`, фоновая автодоставка pending-уведомлений и восстановление после reopen) передавать родителю **весь финальный отчёт каждого субагента целиком**, убрав деление бюджета на `len(models)` (`subagent.py:2781, 3015–3019`) и на `len(notes)` (`subagent_jobs.py:536, 1084–1086`), оставив только явный высокий предохранитель `max_output_chars` против аномальных многомегабайтных дампов (без молчаливой потери текста);
    - согласовать контракт финального ответа с `G:\GitHub\AgentRelay` (`Invoke-Agent.ps1:2114–2156, 2241–2255`, где ACP-провайдеры `Dsh`/`Kimi` сейчас склеивают все `agent_message_chunk`, включая промежуточный прогресс перед tool calls, в один `report.answer`): выделить отдельное поле финального ответа по границам сообщений/ событий провайдера (без наивного деления по `\n\n`, сохраняя обратную совместимость `answer`), чтобы родитель получал именно итоговый отчёт, а не промежуточные сообщения прогресса;
    - согласовать настройку `max_output_chars` в Settings, `docs/subagents.md`, обновить старые тесты усечения (`tests/test_subagent.py:1178–1181, 1835–1875`, `tests/test_web_subagents.py`) и добавить сквозной тест `progress → tool_call → длинный финальный отчёт` с проверкой полного текста в следующем запросе родителя.
  - **Полный путь рекурсивной агрегации вложенных субагентов `Leader` (`subagent_usage.py`, `subagent.py`):** включить вложенные `subagents_*` (`cost_usd`, `count`, `tokens`, `priced_count`, `unpriced_count`) во весь конвейер — нормализацию, сохранённый baseline, вычисление delta при `resume_id`, ledger и replay (с защитой от двойного счёта при `max_depth=2`, тестами повторного `resume`, смешанной `priced`/`unpriced` стоимости, параллельных завершений и отсутствия дочернего `meta.json`).
  - **Профилирование и улучшение `workspace audit` без ослабления fail-closed защиты** [route: no-openai]
    (`subagent_audit`):
    - измерить отдельно вклад `git status --porcelain=v1 -z -uall`, проверки индекса/HEAD, dirty hashing, ограниченного Windows `_sample_clean_git` (32 MiB / 512 записей) и non-git `_scan_metadata`; устранить измеренные узкие места, **сохраняя** документированные проверки staged/HEAD и Windows same-size/restored-mtime (`docs/subagents.md:308–344`);
    - сделать `AUDIT_MAX_SECONDS` настраиваемым (сохранив module-level hook для `tests/test_subagent.py:3499`) и поднять дефолт под медленный диск Windows;
    - явно различать в отчётах/UI `underlying_status` и конкретную причину `integrity.incomplete` (timeout vs read error vs confirmed `violation`), сохраняя fail-closed контракт `AUDITED`-режимов и явные правила `resume_id`/retry (любое изменение `status` при timeout допустимо только как отдельное явное решение с обновлением контракта `tests/test_subagent.py:3488–3540`, `3536–3539` и `docs/subagents.md:327–344`).

- [ ] **R.6. Новый модульный фронтенд (`web-ui/`: TypeScript + React + Vite) и атомарный выпил legacy UI + IDE-комбайна**
  - **Извлечение полного инвентаря не-IDE backend-контрактов до удаления `workbench.py` / `gitflow.py`:**
    - перенести в чистые core-модули и `/api/*` **все** сохраняемые не-IDE операции: ошибки/валидацию (`WorkbenchError`, `require`, `endpoint`, `validate_advanced`, `locked`), Git worktree и ветки (`worktree.py`: `new_worktree`, `in_related_worktree`, `summary`, `default_branch`, `web_url`, `main_worktree`, `pull_request`, `forget_pull_request`, `quick_action`, `commit_all`, `push`, `create_pr`, `merge_back`, `switch`, `branch`, `git`/`run`/`git_root`), `idle_folder`, `config_problem` / `repair-config`, а также все не-IDE действия (`connections*`, `limits`, `limits-install`, `skills` / `skill`, `tasks` / `activity`, `usage`, `health`, `workspaces`, `trash`, `restore`, `cleanup`, `purge`, `advanced`, `endpoint-key`, `model-metadata`, `save-as`, `promote`, `ui-state`).
  - **Сквозная интеграция сборки и упаковки (до переключения UI):**
    - проект `web-ui/` (TypeScript strict, React, Vite, `vitest` — строго MIT/Apache-2.0 зависимости, `web-ui/package-lock.json`, лицензионный/`npm audit` и обновление `THIRD_PARTY_NOTICES.md`);
    - сборка в `src/freehand/web_dist/`, рекурсивная раздача вложенных hashed assets и SPA-fallback с CSP в `server.py`, включение `web_dist/**/*` в `pyproject.toml` package-data (wheel/sdist) и сохранение WAV-пути для `notify_sound.py`; явно определить способ доставки `web_dist` для установки/обновления CLI (`install.sh` / `freehand update` — например, установка из релизного wheel с вложенным `web_dist` или build-hook сборки фронтенда) и проверить чистую установку smoke-тестом;
    - сквозная сборка фронтенда в `desktop/package.json` (перед `bundle:cli`/Electron packaging), `desktop/development.js` (рекурсивная dev-раздача и MIME), `build.ps1`, `.github/workflows/ci.yml`, `.github/workflows/release.yml` (сборка `web-ui/` перед `uv build` + проверка наличия `web_dist` в wheel/ sdist), `.github/workflows/desktop-release.yml`, `tools/ci/build.py` (новые локальные стадии `tsc`, `vitest`, `npm audit` для `web-ui`, TS/TSX file selection и замена устаревшего `node --check src/freehand/web/*.js`).
  - **Явная state-машина и `DesktopBridge`:**
    - типизированный стор списка проектов и сессий, отменяемой загрузки чата (`AbortController` + chunked replay), черновиков с единым инвариантом pending-folder (`openingCwd`) и ревизионной синхронизацией через `ui_state` (`/api/ui-state`), вложений, `outbox`, `todos`, `keepalive`, `suggestions` и единого мультиплексированного SSE-клиента из `R.5`;
    - **перевод аварийного восстановления Desktop на `/api/ui-state`:** до удаления `/api/workbench/*` обновить `desktop/main.js::replayRecovery()` (`:384–389, 426–427`) и `tests/desktop_service.js` на `/api/ui-state` (проверив запуск с непустым `draft-recovery.json` и `ack` только после успешной записи);
    - типизированный `DesktopBridge` (нулевая жёсткая привязка к Electron): полностью заменяет прямые обращения `desktop/main.js` и `updates.js` к renderer-глобалам (`view`, `keepDraft`, `saveDrafts`, `notice`, `window.freehandStorage?.flush()`), сохраняет `setShortcuts` / `onCommand` и обновляет Desktop smoke-пробу.
  - **Удаление правого верхнего блока кнопок шапки (`#head .head-tools`) с сохранением всех полезных функций:**
    - в шапке чата **нет** кнопок `#more` (`⋮`), `Workspace overview` и `panelToggle` — правый верхний угол чист (под системный `titleBarOverlay` `- □ ×` на Windows Desktop из `R.7`);
    - действия сессии (`Rename`, `Pin`, `Archive`, `Copy transcript path`, `Export`, `Undo`, `Rewind`, `Copy last reply`, `Delete`) живут в контекстном меню / кнопке `⋯` строки сессии в левом сайдбаре (с явной привязкой `Undo`/`Rewind`/`Copy last reply` к выбранной сессии);
    - инспектор контекста модели (`Look inside the model's context`) открывается по клику на `Context ...` в статус-баре `#session-usage`;
    - `Copy working directory` доступен по клику на путь проекта в шапке (`#crumb`) и в меню проекта в сайдбаре.
  - **Полный перенос всех сохраняемых UI-модулей:** `Sidebar` (Projects, Conversations, Pinned, Activity, Search, Settings, Limits), `ChatHeader` (путь + редактируемый заголовок, drag-область для Desktop), `Timeline` (лента, Markdown, диффы, вложения, карточки инструментов), `Composer` (ввод, вложения, ветка/worktree `⑂`, пикер моделей по всем `connections`, существующие `suggestions`, `todo-progress`, `session-usage`, `keepalive`), **все не-IDE страницы `Settings`** (`General`, `Appearance`, `Shortcuts`, `Connections/Models`, `Prompt Cache`, `Context`, `Subagents`, `Skills` с редактором/slash-expansion, `Usage`, `Workspaces`, `Trash`, `About` с проверкой обновлений — без вырезанного `MCP`), модалки (`QuickSwitcher`, `ContextInspector`, `RewindDialog`).
  - **Атомарная зачистка legacy UI и IDE-комбайна:**
    - удалить legacy фронтенд (`src/freehand/web/app.js`, `workbench.js`, `panels.js`, `terminal.js` и старые CSS) и IDE-backend (`workbench.py`, `gitflow.py`, `html_preview.py`, `terminals.py`, `windows_terminal.py`, `terminal_child.py`, маршруты `/api/workbench/*` и terminal endpoints); убрать `--hidden-import freehand.terminal_child` в `desktop/scripts/bundle-cli.js` и ветку `__terminal__` в `desktop/bundle_entry.py`;
    - перевести браузерные тесты Chrome/CDP (`--require-browser`, включая замену `test_web_workbench.start` в 20 тестовых файлах, `tests/test_brand_assets.py` и `tests/test_desktop_service_ui.py`), обновить CI (убрать terminal smoke в `ci.yml`, `tools/ci/build.py`, `tests/test_ci.py:158`, `test_windows_desktop.py`, `test_web_daily.py`), **разделить смешанные тестовые файлы** и перенести общие фикстуры до удаления исходных модулей (`tests/test_desktop_workbench.py` — сохранить запуск `desktop_recovery.js`, `desktop_service.js`, `desktop_development.js`; `tests/test_workbench.py` и `tests/test_gitflow.py` — сохранить проверки `ui_state`, Undo, `worktree`, экономики и подключений; `tests/test_web_files.py` — сохранить безопасность Markdown-ссылок, CSP и фикстуру для `test_web_ui.py`; `tests/test_web_panels.py` — сохранить отображение моделей в composer и helper `run` для `test_web_syntax.py`; `tests/test_web_preview.py` — сохранить просмотр/зум/фокус изображений из ответа; `tests/test_windows_headless.py` — сохранить Web-сеанс без terminal-части), удалить чисто IDE-тесты (`test_terminal*.py`, `test_html_preview.py`, `test_web_file_review.py`, `test_snapshot_repository_terminal.py`) и добавить быстрые `vitest`-тесты стора и state-машины.

- [ ] **R.7. Чистое frameless-окно Windows Desktop, shortcut dispatcher и единый канал обновлений форка**
  - **Убрать верхнюю полосу нативного titlebar и строку меню `File  Edit  View  Window  Help` на Windows:**
    - `Menu.setApplicationMenu(null)` на Windows; на macOS оставить минимальное `appMenu` + `Edit`; на Linux сохранить стандартную системную рамку без `titleBarStyle: "hidden"`;
    - `BrowserWindow` на Windows с `titleBarStyle: "hidden"` и `titleBarOverlay` (динамическая синхронизация цветов с `web_theme` через `win.setTitleBarOverlay(...)`, высота согласована с `#head`, кнопки `- □ ×` ложатся в свободный правый верхний угол шапки чата; CSS-класс `.desktop.win` для drag-зон и отступа под overlay, без слома обычного браузера, максимизации, DPI-масштабирования, fullscreen и модальных окон);
    - drag-зона (`-webkit-app-region: drag`) на верхней полосе сайдбара и шапке чата (с `no-drag` на всех интерактивных элементах).
  - **Отдельный shortcut dispatcher (вместо `buildMenu()`):**
    - реализовать единый dispatcher на `win.webContents.on("before-input-event")` в `desktop/main.js`, читающий `state.json.shortcuts` и переводящий accelerators в `tell(...)` / системные команды `webContents` (Zoom, Reload, DevTools, Fullscreen); убрать повторный вызов `buildMenu()` из `ipcMain.handle("set-shortcuts")` (`desktop/main.js:509–519`), чтобы редактирование горячих клавиш в Settings никогда не возвращало нативное меню Windows;
    - задать явную политику editable-полей (не перехватывать обычный ввод и стандартные Cut/Copy/Paste/Undo/Redo/ SelectAll), сохранить пользовательские bindings и все рабочие хоткеи (`Ctrl+N`, `Ctrl+K`, `Ctrl+O`, `Ctrl+F`, `Ctrl+G`, `Ctrl+Shift+G`, `Ctrl+,`, `Ctrl+B`, `Ctrl+R`, `Ctrl+Shift+I` / `F12`, Zoom `Ctrl+=`/`-`/`0`, `F11`), очистить allowlist `set-shortcuts` от всех удалённых IDE-ключей (`files`, `git`, `terminal`, `panel` и IDE-пунктов `tasks`/`health`, безопасно игнорируя старые ключи в `state.json.shortcuts`); покрыть тестом каждый заявленный хоткей и отсутствие меню после `set-shortcuts`.
  - **Единый канал обновлений, установки и метаданные форка (`Artemonim/FreeHand` вместо `microsoft/FreeHand`):**
    - перевести на репозиторий форка **все** пути обновления, установки и публикации: `desktop/updates.js`, `desktop/package.json` (`homepage`, `build.publish.owner/repo`), `desktop/scripts/release-updates.js:8`, `desktop/main.js::INSTALL` (`:23, 445`), `src/freehand/cli.py::SOURCE` (`:25, 1303`, команда `freehand update`), `install.sh:4–10`, `pyproject.toml` (`project.urls`), `src/freehand/runtime/providers.py:955–960` (`HTTP-Referer`), а также пользовательские команды установки/релизов в `README.md` (включая старые Windows-ссылки `chynggi/FreeHand-Windows` и upstream PyPI-инструкции `pip/uv tool install freehand-ai` — заменить на установку форка), локализованных `README*.md`, `desktop/README.md`, `docs/releasing.md`, `docs/container.md:26` и `docs/benchmarks.md:10` (сохраняя исторические ссылки на `microsoft/FreeHand` как источник форка и `LICENSE`);
    - сохранить авто-проверку обновлений при старте (`main.js:430`), ручную проверку в Settings → About, системный трей (`tray`) и уведомления; синхронно обновить тесты (`tests/desktop_updates.js`, `tests/desktop_release_updates.js`, `tests/desktop_build_dependencies.js:68–85`, `tests/desktop_development.js:128–137`, `tests/test_packaging.py:126–175`, `tests/test_release_workflows.py:92–96, 210–214`, `tests/test_provider_http.py:124`).

- [ ] **R.8. Сквозная приёмка Reborn (автоматическая в worktree + операторский smoke)**
  - **Автоматическая приёмка в worktree:** полный зелёный прогон локального CI (Python 3.12+ `pyflakes` + stdlib-проверка `runtime/` + `pytest` + `tsc --noEmit` + `vitest` + `npm audit`/лицензии `web-ui/` и `desktop/` + Chrome/CDP `--require-browser` + `desktop/` `test:build-deps`/`test:updates` + Desktop smoke).
  - **Операторская приёмка после promotion в `dev` и `.\run.ps1 update`:** замер сокращения кодовой базы и размера `desktop/` бандла, ручной Windows Desktop smoke (frameless окно без menu bar при разном DPI/максимизации, чистый правый верхний угол, изменение Shortcuts не возвращает меню, смена ChatGPT ↔ OpenRouter ↔ Kimi Coding внутри одного чата, открытие legacy-сессии, работа `Leader` с полной агрегацией стоимости и стабильным workspace audit).

---

## Трек 3. Инспектор «Agents / Jobs / TODO» и UX-улучшения поверх нового TS UI

**Цель:** реализовать мониторинг команды агентов, хронологическую ленту, Multi-Pane Split-Screen, планировщик промптов, расширение автоподсказок и Watchdog уже на чистом модульном TypeScript UI из **Трека 2 Reborn** (без костылей поверх старого `app.js` и без возвращения вырезанной IDE-панели).

- [ ] **3.1. Самостоятельная панель-инспектор «Agents / Jobs / TODO» (`web-ui/src/components/AgentsInspector/`)**
  - Лёгкая выдвижная/док-панель мониторинга текущей сессии в новом TS UI — **без** возвращения вырезанных IDE-вкладок (`Changes`/`Files`/`Git`/`Preview`/встроенный `Terminal`) и **без** кнопок в правом верхнем углу шапки.
  - Точки открытия: клик по счётчику субагентов или `#todo-progress` в composer/статус-баре, пункт в левом сайдбаре (`Activity`, сохраняя саму страницу `Activity` отдельной) и горячая клавиша (состояние открыта/закрыта сохраняется в настройках).

- [ ] **3.2. Три секции инспектора (`Subagents`, `Background Bash`, `TODO`)**
  - Секция **Subagents**: **все** активные субагенты — и фоновые (`background_jobs`), и текущие foreground-вызовы, плюс **серверный discovery и SSE-события живого дерева вложенных джобов `Leader`** (в дополнение к агрегации расходов из `R.5`), с восстановлением после reload и недавними завершёнными из snapshot/SSE с защитой `jobs_after`/`jobs_resync`; `route`, `mode`, длительность, статус, стоимость, кнопка Cancel для отменяемых фоновых джобов, копирование пути артефакта.
  - Секция **Background Bash**: активные и недавние `bash_jobs` из snapshot/SSE (команда, длительность, live-хвост вывода, кнопка Stop, путь к логу).
  - Секция **TODO**: список из `todos.json` со счётчиком `done / total` и подсветкой `in_progress` / `blocked`.

- [ ] **3.3. Документация и тесты Web API / UI**
  - Обновить `docs/web-ui.md`, удалить устаревший `docs/workbench.md` и поправить ссылку на него в `README.md:138`.
  - Покрыть `tests/test_web_agents_panel.py` (REST/SSE/reload/resync, foreground+background+вложенные субагенты, `bash_jobs` и `todos`) + компонентные/браузерные тесты в `web-ui/` и `tests/test_web_interactions.py`.

- [ ] **3.4. Отключить отмену активного хода по одиночному `Esc` в Web/Desktop UI**
  - Убрать мгновенное прерывание выполняющегося хода (и связанных субагентов) по случайному одиночному нажатию `Esc` в Web/Desktop UI (оставив явную кнопку Stop и/или opt-in настройку `cancel_on_escape: false` в UI; при этом `Esc` по-прежнему закрывает модальные окна, меню и подсказки composer).
  - Покрыть регрессионным тестом в `tests/test_web_interactions.py`: одиночный `Esc` во время активного хода не шлёт cancel, а закрытие модальных окон/подсказок по `Esc` сохранено.

- [x] **3.5. Убрать спам-напоминания `[harness] The user hasn't heard from you in a while`** *(закрыто в `34938b8`, H6)*
  - В `src/freehand/runtime/progress.py` и `runtime/agent.py` реализованы пауза таймера на время выполнения инструментов и активных фоновых задач (`tool_work()` / `continuation()`), `REMINDER_COOLDOWN_S = 300` и жёсткий предел `MAX_REMINDERS = 3` без сброса счётчика в `observe()` при сохранении `progress.PROMPT`.
  - *(Опционально на будущее: если понадобится, вынести отключение инъекции `REMINDER` в отдельный флаг `silence_reminders`.)*

- [ ] **3.6. Мягкие уведомления харнесса о размере контекста для ручного compaction (`runtime/agent.py`)**
  - Начиная с **250k токенов** (или `min(250_000, int(0.6 * context_window))` для моделей с меньшим окном) и далее каждые **+100k токенов** (250k, 350k, 450k…) вставлять одноразовое мягкое `[harness]`-уведомление вида «контекст достиг X / Y токенов; при необходимости вызови `checkpoint` для очистки истории».
  - После успешного compaction счётчик порогов пересчитывается от нового размера контекста, чтобы не спамить на каждом ходе и не сжигать prompt cache на коротких сессиях; покрыть в `tests/test_compaction.py`.

- [x] **3.7. Полная экономика команды — полировка H5 (`b0b154f`)**
  - Реализованы частично известная стоимость (`$X.XX+`), `subagents_priced_count` / `subagents_unpriced_count`, суммирование `turn.completed` для Codex, чтение ACP/`USAGE_*` и UI-разбивка `Root` / `Subagents` / `Team total`.
  - *(Оставшийся дефект рекурсивной агрегации вложенных субагентов `Leader` закрывается в `R.5`.)*

- [ ] **3.8. Хронологическая лента инструментов и фикс `[harness]` в заголовке (`web-ui/`, `session.py`)**
  - В компоненте `Timeline` (`web-ui/`) перестать складывать все вызовы инструментов хода в один общий блок внизу под всем текстом: каждый новый текстовый прогресс-блок модели закрывает предыдущий кластер инструментов, а следующие инструменты открываются новым компактным блоком *под* этим текстом (текст → шаги → текст → карточка субагента).
  - Схлопывать повторяющиеся `subagent_jobs(wait)` (`timed_out` → `ok`) в счётчик/статус внутри карточки родительского `subagent` по `job_id`, а не плодить десятки отдельных строк в ленте.
  - В `session.py` исключить служебные `[harness]`-сообщения (например, `[harness] the user interrupted your previous turn.`) из автозаголовка и заголовка сессии в сайдбаре/шапке.

- [ ] **3.9. Нативный горизонтальный Multi-Pane Split-Screen — 2–3 сессии рядом (`web-ui/`)**
  - Благодаря модульному TS UI (`R.6`) и серверному мультиплексированному SSE из `R.5` реализуется **нативно без `iframe ?pane=1`**: единый левый сайдбар, переключатель горизонтального сплита (**1 / 2 / 3 колонки рядом** с перетаскиваемыми разделителями), собственные независимые `ChatPane`-экземпляры и инспектор `Agents / Jobs / TODO`, привязанный к активной колонке.
  - В левом сайдбаре: обычный клик открывает сессию в активной колонке, `Ctrl+Click` или кнопка `⊞` — в новой горизонтальной колонке; подсветка открытых панелей (`P1`/`P2`/`P3`), точки статуса и мини-бейдж работающих субагентов.
  - Единый мультиплексированный SSE-поток (`R.5`) с независимыми `(session_id, event_cursor, jobs_cursor)` гарантирует, что 2–3 колонки + `fetch`-запросы не упираются в браузерный лимит HTTP/1.1 и resync одной колонки не сбрасывает соседние.

- [ ] **3.10. Кнопки `#schedule` / `#queue` / `#send`, удаление `#composer-shortcuts` и планировщик промптов**
  - **Кнопки в `Composer` (`web-ui/`):** справа от пикера модели в порядке `[#schedule]` (таймер) · `[#queue]` (песочные часы) · `[#send]` (мгновенная отправка / `Stop` при `busy && !typed`); фиксированное присутствие без скачков раскладки, горячие клавиши в `title` (согласовать `Stop` с пунктом `3.4`, если отмена по одиночному `Esc` отключена):
    - `#queue`: активна на `busy` при наличии текста/вложений и `"queue"` в `message_modes` (`send("queue")`); `disabled` на `idle` / при пустом вводе / загрузке файлов; хоткеи `Enter`/`Ctrl+Enter`/`Shift+Enter` сохранить.
    - `#schedule`: активна при непустом тексте/вложениях на `idle`, `busy` и новой сессии; открывает поповер с пресетами (`+15m`, `+1h`, `+3h`, `Tomorrow 09:00`), `<input type="datetime-local">` (`min=now`, дефолт `now+15m` кратно 5 мин), показом локальной TZ/относительного времени и валидацией `run_at > now`.
  - **Без `#composer-shortcuts`:** не показывать строку подсказок хоткеев под composer; сохранить `#session-usage` и keep-alive без лишней пустой полосы, а статус `state.elsewhere` выводить явно (например, через `#notice`).
  - **Серверный планировщик (`Hub` в `server.py`, `control.py`, `export.py`, `daemon.py`):**
    - персистентное хранение в `<session>/.state/scheduled.json` (атомарная запись) и `<session>/.state/scheduled/images/`; фоновый daemon-поток с `threading.Condition.wait` без polling;
    - при старте `Hub` заряжать сохранённые задачи: `run_at > now` → ждать; просрочка ≤60 с → выполнить; просрочка >60 с → пометить `status: "missed"` (не запускать самовольно);
    - в `Hub.idle_for()` возвращать `0.0` при наличии активных `status == "scheduled"`, чтобы демон не выходил по простою до срабатывания таймера; чистить задачи при удалении сессии;
    - в момент `run_at`: `idle` → `steer`, `busy` → `queue`, `elsewhere`/ошибка → `missed` с причиной.
  - **API, SSE и UI `#outbox`:** `overview.scheduled_messages: true`, `Controller.state().scheduled_messages`, `POST /api/sessions/{id}/schedule` (валидация `> now`, лимиты `IMAGES_MAX`/4MB), `PATCH .../schedule/{sid}`, `POST .../schedule/{sid}/send-now`, `POST .../unschedule` (409 если уже отправлен), `GET .../scheduled-images/{name}` (защита от path traversal), SSE `schedule_changed`; карточки `.note.scheduled` / `.missed` в `#outbox` с действиями `Send now`, `Reschedule`, `Take back`.
  - **Тесты:** детерминированные тесты планировщика (`tests/test_scheduled_prompts.py`: валидация, `idle`/`busy`, `send-now`/`PATCH`/`unschedule`/409, рестарт `Hub` + `missed` >60s, `Hub.idle_for()`) и UI-тесты кнопок, поповера и `#outbox`.

- [x] **3.11. Встроенный инструмент безопасного checkpoint-сжатия `transcript.json` (`checkpointtool.py`, `57a786b`)**
  - Реализован встроенный инструмент `checkpoint` (включён по умолчанию, opt-out `enabled: false` / `--vanilla`) с атомарной перезаписью `transcript.json`, бэкапом `_last_good`, дословным сохранением всех `user_origins` и целостностью пар `tool_call`/`tool_result`.

- [ ] **3.12. Расширение подсказок следующего промпта на отдельную быструю модель (`suggestions.py`, `web-ui/`)**
  - *База уже есть и переносится в `R.6`:* `suggestions.py`, `web/suggestions.js`, `#next-question`, принятие `Tab`/`→` (сейчас использует модель самой сессии и выключено по умолчанию из-за передачи контекста и расхода).
  - **Дельта развития:** добавить выбор отдельного `connection` + дешёвой быстрой модели для подсказок, политику включения при явно настроенной модели подсказок (сохраняя пользовательское отключение и не отправляя текст другому провайдеру без явного выбора) и офлайн-тесты через scripted provider.

- [ ] **3.13. Гибридный ETA и Watchdog зацикливания в GUI (`web-ui/`, `control.py`)**
  - Расчёт прогресса и ориентировочного ETA по данным `todos.json` (Трек 2) + темпу закрытых шагов/субагентов.
  - Watchdog зацикливания: локальные эвристики повторяющихся раундов/ошибок + кнопка/триггер дешёвого read-only анализатора состояния сессии в Web/Desktop UI. Мягкий алерт оператору (в шапке/уведомлении) с объяснением причины, **без слепых авто-киллов и без необратимых блокировок**.

- [x] **3.14. Включение форк-фич по умолчанию, режим `--vanilla` и паритет `Freehand`-субагентов с ACP (`bcb5dc4`)**
  - Дефолты `bash_jobs`, `subagent.auto_background`, `file_tools` переведены на `true`, добавлен флаг `--vanilla`, обновлено описание `subagent` и добавлена поддержка `resume_id` после таймаута/прерывания для `Freehand`-субагентов.

- [x] **3.15. Динамический `context_window`, кэш OpenRouter `/models` и наследование `model_options` (`c981b3c`, `9d9de9e`)**
  - Реализован скоупированный кэш `/models`, fallback по календарному суффиксу (`-MMDD`), изоляция endpoint credentials и наследование `model_options` + `request_extra` из уникально совпавшего подключения (дальнейшая унификация на `connection` — в `R.4` и `4.1`).

- [ ] **3.16. Инструменты чтения и поиска файлов (`read_file`, `grep`, `glob` в `file_tools`)**
  - Лёгкие stdlib-инструменты чтения диапазонов строк и поиска по дереву без холодного старта `pwsh`/`bash` на Windows и без раздувания контекста сырыми дампами; включены по умолчанию в `file_tools` (opt-out `enabled: false` / `--vanilla`), полностью блокируются в `--no-tools` / `FREEHAND_DISABLE_TOOLS=1`.

---

## Трек 4. Усиление контракта субагентов (по итогам 3-вендорного аудита Techlead 2.0)

**Цель:** закрыть два runtime-пробела для делегирующих карточек `Leader` / `Leader safe`: гарантированное наследование профиля подключения и техническую фильтрацию доступных дочерних маршрутов.

- [ ] **4.1. Операторский переход карточек субагентов на `connection` и закрытие legacy `provider_args`**
  - *Техническая основа (`--connection`, опц. `--auth`, `cli.py`, `runtime/subagent.py::_FREEHAND_NEW_ONLY`, изоляция `api_key_env` при `--api-base` в `tests/test_key_stays_with_its_service.py` и синхронизация `G:\GitHub\AgentRelay`) реализуется в `R.4`.*
  - После выката `R.4` и `AgentRelay`: перевести все `provider: "Freehand"` карточки в `~/.freehand/config.json` (включая `Leader`, `Leader safe`, `Explorer`, `Middle SWE safe`, `Test Engineer`, `Verifier Pro*`, `Advisor`) на явную ссылку `connection` без копипасты `--provider`/`--api-base`/`--api-key-env`, проверить совместимость и убрать устаревший fallback по косвенному совпадению URL.

- [ ] **4.2. Технический фильтр маршрутов `allowed_models` и fail-closed контроль провайдеров (`runtime/subagent.py`)**
  - Добавить опциональное поле `allowed_models` (`list[str] | null`) и опциональный `deny_providers` (или классификацию запрещённых провайдеров/подключений) в `subagent.models.<alias>`:
    - `null` = нет дополнительного ограничения; `[]` = ноль разрешённых маршрутов;
    - единая эффективная выборка применяется везде: при построении `tool_spec`, выборе `default_model`, одиночном `model`, fan-out `models` (отказ всего недопустимого batch до запуска) и `resume_id`;
    - fail-closed валидация эффективного провайдера и FreeHand-подключения на каждом вызове (чтобы переназначение разрешённого алиаса на `Codex` или OpenAI/ChatGPT не обходило restricted-изоляцию `Leader safe`, а `Leader` физически не мог вызвать `Leader` / `Leader safe`).
  - Проброс ограничения дочернему FreeHand-процессу через env-переменную (`_launch_env`) с пересечением по цепочке (повреждённое значение → fail-closed запрет делегирования) и защитой переменной в `runtime/shellenv.py` (`GUARD_ENV`).
  - Сохранить поддержку поля в Web Settings: `session.SUBAGENT_ROUTE_FIELDS`, `save_subagent_settings`, `tests/test_web_subagents.py`, `docs/subagents.md`.
  - Покрыть `tests/test_subagent.py`: валидация, фильтрация `tool_specs`, `null` vs `[]`, отказ batch/resume/ `default_model`, смена провайдера у разрешённого алиаса, пересечение env по цепочке и битый env.

- [ ] **4.3. Советник как спецагент (`Advisor Special Agent` со встроенным Mixture-of-Agents и `<session_telemetry>`)**
  - Вывести Советника из обычных субагентов в выделенный **спецагент** с отдельным меню/панелью в Web/Desktop UI и единой точкой вызова для Техлида (вместо ручной сборки `models=[...]`).
  - **Системная инъекция `<session_telemetry>`:** автоматически подмешивать в запрос Советника достоверную телеметрию текущей сессии (локальное время, `run`/`session`, расход корня и субагентов, историю раундов `Verifier`, актуальный `todos.json`, сводку `git diff --stat`), избавляя от ручного пересказа.
  - **Встроенный Mixture-of-Agents (MoA) под капотом:** параллельный опрос настроенной панели кросс-семейных моделей (с учётом маршрутных зон `Standard` / `safe`, защитой от 429 и запретом одиночного вердикта недоверенной модели без кворума), синтез кворума, строгий бюджет чтений и **quorum fast-return** (не ждать 20 минут одного тормозящего панелиста, если кворум уже собран и истёк короткий grace-таймер).
  - *Связанная внешняя синхронизация (`G:\GitHub\AgentRelay`):* разделитель `\n\n` между `agent_message_chunk`, экспорт `USAGE_*` и стартовая диагностика DSH ACP уже закрыты (`c6ae237d`).

---

## Трек 5. Эксплуатация, 3-машинная топология, удалённый доступ и удалённый CI

- [ ] **5.1. Выборочный перенос идей и патчей из `upstream/main` (по потребности)**
  - После отпочкования в **Треке 2 Reborn** регулярный 3-way `git merge upstream/main` отменён; периодически просматривать релизы `microsoft/FreeHand` и точечно переносить только реально полезные фиксы/идеи.

- [ ] **5.2. Оценка перевода Kimi-карточек субагентов на `provider: "Freehand"` (опционально)**
  - Опираясь на встроенный профиль **Kimi Coding** из `R.2` (`https://api.kimi.ai/coding/v1`, с проверенным в `R.2`/`R.8` идентификатором модели), сравнить `provider: "Freehand"` против `provider: "Kimi"` (Kimi CLI ACP) на реальных ревью-прогонах с учётом стабильности, стоимости, прогресс-таймаутов (H10 уже работает для всех провайдеров) и удобства транскриптов.

- [ ] **5.3. Целевая топология 3 машин (архитектурный ориентир после Треков 1–4, включая Трек 2 Reborn)**
  - **ПК-1 (Win 11, 96 ГБ RAM):** главный Desktop/FreeHand-хост и рабочие репозитории.
  - **Linux VDS/BM:** запуск Google Antigravity + Claude-маршрутов + слепой `Noise_IK`-relay.
  - **ПК-2 (Win 11):** второй универсальный тёплый CI-слот и резервный исполнитель.
  - Все новые компоненты строятся поверх ядра FreeHand (MIT) строго без AGPL/GPL-зависимостей.

- [ ] **5.4. Пилот удалённого доступа: Paseo (Apache-2.0) / Happier (MIT)**
  - После завершения Треков 1–4 (включая Трек 2 Reborn) провести короткий пилот Paseo / Happier как референса удалённого веб/мобильного управления сессиями (оценка UX, reconnect, мобильных уведомлений и совместимости с FreeHand).

- [ ] **5.5. `ControlPlane API` + Оверлорд + `OptChat`**
  - Единый тонкий `ControlPlane API` поверх нескольких сессий/проектов FreeHand для централизованного мониторинга, супервизии и маршрутизации задач (слой Оверлорда и `OptChat`).

- [ ] **5.6. Слепой `Noise_IK`-relay (Linux VDS/BM) + тонкий Kotlin/Compose Android APK**
  - End-to-end шифрование `Noise_IK`: сервер-ретранслятор не имеет доступа к исходному коду, транскриптам, токенам и секретам.
  - Тонкий нативный Android-клиент (Kotlin/Compose) для просмотра статуса, коротких ответов и push-уведомлений о завершении хода, вопросах агента и срабатывании Watchdog (`3.13`).

- [ ] **5.7. Межкомпьютерный `AgentRelay` и удалённый тёплый CI (ПК-2 / Linux)**
  - Доставка рабочего дерева на удалённый CI-слот единой ~50-строчной git-delta механикой: локальный временный `GIT_INDEX_FILE` → `git write-tree` → `git commit-tree` → `git push` во временную ссылку `refs/ci/<run_id>` (без мутации рабочей ветки и без копирования `.env`/секретов).
  - На удалённом воркере: fetch `refs/ci/<run_id>` + `git checkout --force` + **`git clean -fd` (СТРОГО без `-x`)**, чтобы сохранять тёплые `.venv`, кэши mypy/ruff/pytest и сборочные артефакты.

- [ ] **5.8. Backlog по мере реальной боли (`G:\GitHub\TechleadBot\docs\DESIGN.md`)**
  - Переходить только при появлении измеримой боли в эксплуатации: очередь `Workspace Slots`, попроектный изолированный Chromium-профиль, выделенный `worker-shim.exe`.

- [ ] **5.9. Внешний ребрендинг в `Superhand` и A/B бенчмарк (базовый `--vanilla` режим vs `Superhand`)**
  - Прогнать сравнительный A/B бенчмарк на 30–50 задачах через `integrations/harbor.py` на дешёвой `DeepSeek 1214` (явно передавая vanilla-конфигурацию/переменные окружения в контейнер Harbor и проверяя фактический набор инструментов обеих групп): базовая конфигурация `--vanilla` (`bash` + `view_image`) против `Superhand` (`file_tools` с `read_file`/`grep`/`glob`, `bash_jobs`, `todo_tool`, `checkpoint_tool`) с замером pass rate, wall-time, числа ходов, пикового контекста и стоимости.
  - После стабилизации архитектуры Reborn и Треков 3–4 оформить внешний ребрендинг (имя CLI/пакета `superhand`, директория данных `~/.superhand` с автоматической миграцией из `~/.freehand`, синхронизация `AgentRelay`, иконки и брендинг Desktop-приложения).
