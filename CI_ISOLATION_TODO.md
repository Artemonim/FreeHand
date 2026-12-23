# CI Isolation and Advisory Scope [route: no-openai]

<!-- routing-audit: this entire document inherits [route: no-openai] from its H1 heading. Never read or pass its contents, diffs, or commit history to OpenAI/Codex routes (including read_only). -->

Этот файл описывает только MC6 локальной модернизации CI FreeHand. Все подзадачи наследуют `[route: no-openai]`:
(1) защита рабочей зоны и домашней папки от тестовых записей (audit-hook write-guard с негативными проверками
обхода путей — приграничная категория 1 `route-tagging`), (2) проверка и при необходимости исполнение правила C6
(`TODO.md` строка «C6. Утверждённое временное исключение CI для Pillow» с явным тегом `[route: no-openai]`).

MC6 выполняется строго последним (после коммитов всех Standard-мегакластеров MC1–MC5), только `safe`-карточками
(`Middle SWE safe` / `Senior SWE safe` для кода, `Verifier safe` для кластерного ревью, `Test Engineer` (Kimi)
при `Kimi ∉ authors` иначе `Test Engineer safe` (DeepSeek) для новых тестов, `Verifier Pro` (DeepSeek) для Аудита,
`Verifier Pro safe` (Gemini) для Финальной приёмки если `Gemini ∉ authors` иначе `Verifier Pro` (DeepSeek)).
Панель Советников для MC6 при необходимости — только non-OpenAI (`Advisor`, `Advisor (DeepSeek)`; без `Advisor (Astra)`).

## Оракул и привязанные правила

1. Поручение Архитектора: «Работай как /techlead - берём всё» (подтверждены все 4 этапа плана, включая Этап 4:
   `linux-posix` в Docker, write-guard, `ci_queue`, `-UltraFast`).
2. Проектный `AGENTS.md`:
   - изолированное тестовое состояние: тесты и smoke-серверы используют временный `FREEHAND_HOME` и не трогают
     операторский `~/.freehand`;
   - headless-контракт: тесты и CI не открывают видимых окон;
   - граница модели угроз (local single-user): атакующий с правами того же OS-пользователя (hardlink/symlink/TOCTOU)
     вне модели — не строить hardlink/symlink/TOCTOU-проверки, карантин или зеркала.
   - `AGENTS.md` сам не редактировать без отдельного согласия Архитектора (входит в первый контекст модели).
3. Правило C6 из `TODO.md` (дословная суть и обязательные условия):
   - «Архитектор: «разрешаю B, 7 дней (если сложно, то 30 ок)». `Risk Accepted` на 7 дней, строго до
     `2026-12-29T16:36:00Z` UTC. На 22.12 нет исправленного выпуска. Приложение не использует `ImageMath`, не
     принимает TIFF; изменение этих условий требует пересмотра. Не скрывать находку и не отключать проверку.»
   - «Единственный допустимый отчёт с находкой — свежий `pip-audit` (exit 1), ровно `pillow==13.0.0` и
     `CVE-2026-137940` / `GHSA-rr9w-vmjp-9cg9`, пустые `fix_versions` и `fixes`, без пропусков и расхождений с lock.
     Обязательны видимый `warn`, версия, ID и срок, без кэширования этого результата. Остальные проверки без послаблений.»
   - «При появлении исправления в отчёте или наступлении срока блокировать находку; обновить Pillow и lock, проверить
     весь CI без исключения. Возможна задержка обновления фида: при известном патче перейти на него сразу, не ждать
     срока. Повторный сетевой запрос к другому источнику не добавлять.»
   - Наследование маршрутизации: пункт C6 в `TODO.md` помечен `[route: no-openai]`; менять `TODO.md` или `AGENTS.md`
     в MC6 не требуется (не редактировать `TODO.md` и `AGENTS.md` без прямого указания).

## Часть A. Write-guard (защита рабочей зоны от тестовых записей)

Цель: ни один тест ни в каком дереве (включая прямой `pytest` вне `ci.ps1` и прогон в `ci.ps1`/`xdist`) не должен
изменять исходники/файлы рабочего репозитория или настоящую папку данных оператора `~/.freehand`. Нарушение
обнаруживается до записи и валит соответствующий тест/сеанс, даже если код теста поймал исключение.

### Контракт реализации

- Расположение: `tools/ci/write_guard.py` (stdlib-only, быстрый импорт без импорта `freehand` или pytest в момент
  установки audit hook). Добавить `write_guard.py` в список копируемых файлов `_make_fixture` в
  `tests/test_local_ci.py` (если `pyproject.toml` `addopts` ссылается на него, фикстура `test_local_ci` не читает
  корневой `pyproject.toml` без `lock=True`, но при `lock=True` `pyproject.toml` копируется — тогда `-p` плагин
  в `addopts` обязан находиться в фикстуре: копировать `tools/ci/write_guard.py` всегда в `_make_fixture` и
  настроить путь импорта `-p` так, чтобы он работал и при `pythonpath = ["src", "tests"]`).
- Подключение (обязательно раннее, до импорта тестовых модулей и ранних `conftest.py` записей):
  - В `pyproject.toml` `[tool.pytest.ini_options]` добавить `addopts = "-p ci_write_guard_plugin"` (или модуль в
    `tests/` — но тогда `write_guard` можно держать в `tools/ci/write_guard.py` и ранний загрузчик плагина
    добавляет путь к `tools/ci` через `sys.path` до установки хука: например модуль `tests/ci_write_guard_plugin.py`,
    импортируемый через `pythonpath = ["src", "tests"]`, который сразу импортирует и устанавливает guard из
    `tools/ci/write_guard.py` по пути от `__file__` — `pythonpath` из `pyproject.toml` применяется pytest при
    чтении конфигурации ДО загрузки `-p` плагинов из `addopts`, проверить на реальном pytest 9.1.1!).
  - Проверить взаимодействие с `pyproject.toml` и MC1–MC5: в `tests/test_ci.py:196-223` дочерний pytest запускается
    в `tmp_path` с локальным `pytest.ini` (корневой `pyproject.toml` не подхватывается) — там guard не нужен; в
    `tests/test_ci.py:237-261` дочерний `pytest --collect-only -q` идёт с `cwd=ROOT` и корневым `pyproject.toml`
    — guard обязан установиться и не упасть, не создавая файлов в репо и разрешая чтение.
  - Подключить установку guard также в `tools/ci/build.py` `main()` перед запуском стадий `test`/`coverage`/`browser`
    (для текущего процесса `build.py` — минимум до `execute`, чтобы тестовый lifecycle CI не писал в checkout).
- Защищённые корни (фиксируются каноническим путём `os.path.realpath`/`Path.resolve()` при инициализации модуля,
  до того как `tests/conftest.py::isolated_home` подменит `HOME`/`USERPROFILE`):
  1. Корень checkout (`Path(__file__).resolve().parents[2]`).
  2. Домашняя папка данных FreeHand оператора, вычисленная до фикстур: `(Path(os.path.expanduser("~")) / ".freehand").resolve()`.
     Если вычисленный путь оказывается внутри `%TEMP%` (например, тестовый запуск guard внутри изолированного дома),
     всё равно корректно сравнивать префиксы путей без ложного совпадения корня `%TEMP%` (защищён конкретный путь
     `<user>/.freehand`, а не весь дом).
- Разрешённые записи внутри checkout (узкий белый список, без широких исключений на `src`/`tests`):
  - `<checkout>/.pytest_cache` (и создание самого каталога `.pytest_cache` — при первом pytest до загрузки
    conftest pytest создаёт `.pytest_cache` и staging `pytest-cache-files-*` в корне: учесть! В NotArtemonim для
    этого заранее создавали `.pytest_cache` до старта guard. Сделать так же: при импорте плагина до установки хука
    `os.makedirs(checkout / ".pytest_cache", exist_ok=True)` безопасно, если checkout доступен на запись; а для
    временного staging-файла/каталога `pytest-cache-files-*` разрешить только создание/переименование непосредственно
    связанное с `.pytest_cache` ИЛИ передать в pytest для CI `--cache-clear` не нужен — проще: разрешить ровно
    `<checkout>/.pytest_cache` и временные каталоги `<checkout>/pytest-cache-files-*` при условии, что guard сам
    заранее создал `.pytest_cache` — проверить поведение pytest 9.1.1: когда `.pytest_cache` уже существует,
    pytest пишет прямо внутрь `.pytest_cache` без `pytest-cache-files-*`. Подтвердить тестом первого прогона в
    checkout без `.pytest_cache`.);
  - `__pycache__` каталоги и файлы `*.pyc` / `*.pyc.<digits>` внутри них (pytest assertion rewriting и импорты);
  - `.ruff_cache` (если линтер в дочернем процессе пишет кэш — в CI `ruff format --check` не пишет, но прямой
    запуск тестов может вызывать инструменты — разрешить `.ruff_cache`);
  - `.coverage*` файлы прямо в корне checkout (если тест запускает coverage без указания `COVERAGE_FILE`);
  - Когда `build.py` задаёт `PYTHONPYCACHEPREFIX` (`.ci_cache/pycache`) и `COVERAGE_FILE`/JUnit в `.ci_cache/temp`:
    **НЕ** добавлять весь `.ci_cache` в широкий allowlist по умолчанию для всех тестов. Вместо этого:
    - через переменную окружения `FREEHAND_WRITE_GUARD_ALLOW` (разделитель `os.pathsep`, список точных дополнительных
      корней) `build.py` явно разрешает ТОЛЬКО реальные пути текущего CI-запуска (например `.ci_cache/temp/<run>` для
      `FREEHAND_HOME`/JUnit/`scratch` и `.ci_cache/coverage` для файлов покрытия, `.ci_cache/pycache` для bytecode)
      на время выполнения дочерних процессов тестов и самого `build.py` (внутренние записи `build.py` самого CI в
      `.ci_cache` — служебная работа раннера: guard внутри `build.py` ставить ПОСЛЕ того как раннерские служебные
      пути разрешены через `FREEHAND_WRITE_GUARD_ALLOW`, либо в `build.py` guard ставить только в дочерний pytest
      через `addopts`, а не в сам `build.py`! Решение: guard действует в процессах **pytest**, а в `build.py`
      записи `.ci_cache` являются штатной работой самого раннера — в `build.py` `main()` устанавливать guard не
      обязательно или устанавливать с allowlist всех CI output путей. Предпочтительно: guard ставится в каждом
      процессе **pytest** через `addopts`, включая вложенные pytest дети с конфигом проекта; в `build.py` guard
      не ставится, чтобы не мешать легитимным атомарным записям отчёта/штампов/логов раннером. Проверить: тесты
      `test_local_ci.py` копируют CI во временный `tmp_path` и пишут там — тот tmp checkout для них НЕ защищённый
      корень! Защищённый корень определяется от расположения `write_guard.py` (если плагин загружен из корневого
      checkout `ROOT/tools/ci`, а тест работает в tmp fixture repo — запись tmp fixture repo разрешена, запись в
      настоящий checkout `ROOT` и настоящий `~/.freehand` запрещена! Это важно: не ломать `test_local_ci.py`, который
      копирует файлы в `tmp_path` и запускает там `ci.ps1`/`build.py`).
  - `%TEMP%` / `tempfile.gettempdir()` и системные временные каталоги вне защищённых корней не попадают под запрет
    (защищены только перечисленные protected roots — любой путь вне их разрешён, поэтому `tmp_path` всегда разрешён).
- Аудит-события `sys.addaudithook` (фильтровать до обращения к ФС; никаких `print`/записи файлов внутри hook):
  - `open` (аргументы `(path, mode, flags)`): отклонять, если `mode` содержит любой из `w`, `a`, `x`, `+` ИЛИ `flags`
    содержит `os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND | os.O_TEMPORARY`; если `path` —
    int fd (уже открытый дескриптор) — пропускать (не можем надёжно узнать путь без лишних syscall, задокументировать
    границу); если `path` — путь (`str`/`bytes`/`os.PathLike`), проверять нормализованный путь через
    `os.path.normcase(os.path.realpath(os.fspath(path)))` (для несуществующего файла `realpath` разрешает родителя);
    обработать Windows extended prefix `\\?\` и `\\?\UNC\` перед сравнением (нормализация префикса `\\?\` срезанием,
    `\\?\UNC\server\share` -> `\\server\share`) — это проверка пути записи, а не TOCTOU/symlink-гонки от атакующего.
  - `os.remove`, `os.rmdir`, `os.mkdir`, `os.chmod`, `os.chown` (если есть), `os.utime`, `os.truncate`,
    `os.chflags`/`os.setxattr`/`os.removexattr` (если есть): проверять путь в arg0 (`os.mkdir` для уже существующего
    каталога в разрешённых местах вне protected roots и так разрешён; внутри protected roots `mkdir` существующего
    разрешённого `__pycache__` не должен падать — `os.mkdir` audit event не всегда сообщает exist_ok, но если путь
    уже существует и является каталогом, `os.mkdir` без `exist_ok` сам упадёт `FileExistsError`; чтобы не ловить
    лишних срабатываний на `mkdir(parents=True, exist_ok=True)` в разрешённых путях — разрешённые пути пропускаются
    сразу, защищённые каталоги checkout не являются легитимными для создания новых подпапок, кроме `__pycache__` —
    поэтому для `os.mkdir` в checkout разрешать только создание `__pycache__` и в `.pytest_cache`! Записи существующего
    `os.mkdir` по защищённому пути, не входящему в allowlist, отклонять — тест не должен пытаться `mkdir(exist_ok=True)`
    в корне репо. Учесть это в тестах).
  - `os.rename` (arg0, arg1), `os.replace` (если отдельное событие — в Python `os.replace` генерирует `os.rename` с
    обоими путями, проверить и при необходимости оба события), `shutil.move` (arg0, arg1), `shutil.rmtree` (arg0):
    проверять **оба** пути (нельзя переместить файл из `tmp_path` поверх файла в репо и нельзя переместить файл из
    репо в `tmp_path`!). Если любой из путей в protected root (вне allowlist) — отклонить.
  - `os.link` (arg0, arg1) и `os.symlink` (arg0, arg1): проверять `dst` (arg1, где создаётся ссылка) — и для
    консерватизма `src` при hardlink тоже в модели защиты от случайной порчи (создание ссылки в `tmp_path` на файл
    в checkout безопасно для checkout, но `os.link` тесты создают в `tmp_path` — разрешать `dst` вне protected roots).
    Не блокировать `symlink` в `tmp_path` на `tmp_path`.
  - `sqlite3.connect` (arg0 — путь БД): если строка не `:memory:` и не пустая и не начинается с `file:` URI с
    `mode=memory` — проверить как путь записи (тесты создают sqlite в `tmp_path` — разрешено; запись в checkout
    `workbench.sqlite3` — запрещена).
  - Нативный `shutil.copy2` на Windows использует `CopyFile2`/`CopyFileEx` через C — аудит-событие `shutil.copyfile`
    может НЕ генерироваться (факт из разведки NotArtemonim)! Проверить на этом Python 3.13/Windows или просто
    дополнительно обернуть `shutil.copy2` и `shutil.copytree` (и `shutil.copyfile`) лёгким Python-wrapper в
    плагине, который проверяет destination до вызова оригинала (размер wrapper'а — 20 строк, закрывает реальный
    вектор случайной записи через `shutil.copy2` в checkout).
- Обработка нарушения и фиксация даже при пойманном исключении:
  - Класс `WriteGuardViolation(PermissionError)` с понятным сообщением (путь, событие, защищённый корень).
  - Глобальный список нарушений процесса (до 100 записей + счётчик) + `threading.local` или привязка к текущему
    тесту: в `pytest_runtest_setup` (или hookwrapper) очищать/помечать индекс начала теста, а в
    `pytest_runtest_makereport` (hookimpl на контроллере/worker) проверять, не появились ли новые нарушения за
    фазы setup/call/teardown этого item; если появились и тест иначе прошёл или xfailed — выставить `report.outcome =
    "failed"` и записать в `report.longrepr` / секцию `report.sections` сводку нарушений (пути и события, без
    содержимого секретов — пути в checkout допустимы, никаких токенов). Даже если тест поймал `WriteGuardViolation`,
    запись остаётся в списке нарушений и `pytest_runtest_makereport` валит тест. (Присвоить `report.outcome` внутри
    `pytest_runtest_makereport` wrapper `hookimpl(tryfirst=False)` или `tryfirst=True`? Использовать обычную
    функцию-хук, мутирующую `report.outcome = "failed"` и `report.longrepr = ...` — стандартный приём pytest,
    проверить что `terminalreporter` и JUnit видят `failed`.)
  - В `pytest_sessionfinish` (или `pytest_unconfigure` + обёртка `pytest_cmdline_main` hookwrapper): если список
    нарушений непуст (включая нарушения на уровне session-fixture/module-scope вне item) — перевести `session.exitstatus`
    в `pytest.ExitCode.TESTS_FAILED` (`1`) и напечатать блок с нарушениями. В `pytest_cmdline_main` hookwrapper
    проверять после `yield` и при нарушениях возвращать `1`, если результат был `0` (ловит нарушения в `pytest_unconfigure`).
  - xdist: каждый воркер — отдельный Python-процесс с собственным `sys.addaudithook` (плагин через `addopts`
    загружается и в воркерах). Нарушения в воркере фейлят конкретный `report` этого воркера (который xdist передаёт
    контроллеру — JUnit и exit code контроллера станут failed!). Для нарушений вне item в воркере (в `workeroutput`
    через `pytest_testnodedown` или `workeroutput` словарь в `pytest_sessionfinish`): добавить в `session.workeroutput`
    список нарушений и на контроллере в `pytest_testnodedown` (или `pytest_xdist_node` — простой хук без зависимости
    от xdist: читать `node.workeroutput.get("write_guard_violations")` в хуке `pytest_testnodedown`, проверив имя хука
    xdist: в xdist контроллер получает `workeroutput` в `pytest_testnodedown(node, ...)` — проверить в установленном
    `pytest-xdist` и использовать документированный хук `pytest_testnodedown(node, stats)`); если у worker были
    вне-item нарушения и контроллер ещё не учёл их в failed item — контроллер фиксирует session failure (`session.exitstatus = 1` в `pytest_sessionfinish` контроллера).
- Что guard НЕ покрывает (явно задокументировать в модуле и `CI_ISOLATION_TODO.md`, без раздувания скоупа):
  - Это защита от случайных записей Python-кода внутри процесса pytest, **не OS sandbox**: дочерние процессы
    (`python`, `node`, `pwsh`, `git`, `chrome`) и нативный код через ctypes не перехватываются хуком родительского
    процесса (кроме дочерних `pytest` процессов, которые снова загружают `addopts` из `pyproject.toml` проекта!).
  - Записи в уже открытый файловый дескриптор (`int` fd в `os.write` — `os.write` не имеет пути, можно дополнительно
    перехватывать событие `os.write`? В Python audit events нет `os.write` для fd; открытие на запись уже
    перехвачено в `open`, значит тест не сможет открыть защищённый файл на запись чтобы получить fd. Прямой
    `os.open` тоже генерирует событие `open` с `flags` — проверено: `os.open` вызывает audit event `open` с `(path, None, flags)`. Значит закрытие открытия на запись покрывает получение пишущего fd!).
  - Same-OS-user TOCTOU/symlink подмена путей между проверкой и записью — вне модели угроз (`Rejected`).

### Приёмочные тесты MC6 (пишет независимый Test Engineer своей зоны)

Тесты лежат в отдельном файле `tests/test_write_guard.py` (чтобы `test_local_ci.py` не раздувать, но учесть:
`test_ci.py` проверяет разбиение `core|browser` — новый файл без `chrome_binary` автоматически в `core`, значит
войдёт в `--suite=core` и на Linux, и на Windows! Тесты `test_write_guard.py` обязаны работать на Windows И Linux
поровну — никаких Windows-only путей без ветки `os.name`).
Обязательные поведенческие сценарии (через реальные дочерние процессы pytest в `tmp_path` с копией `pyproject.toml`/
плагина или запуском реального pytest на изолированном дереве — важно: негативные тесты НЕ должны пытаться писать в
НАСТОЯЩИЙ рабочий checkout, чтобы ошибка в самом guard не повредила исходники! Создавать изолированный временный
"checkout" в `tmp_path` со своим `.pytest_cache`, `pyproject.toml` (`-p` плагин), `tests/` и фиктивным "protected
home" (через параметризованный env override `FREEHAND_WRITE_GUARD_PROTECTED` только для тестовой копии плагина —
шов должен быть задокументирован как тестовый конфигурационный вход, не отключающий защиту: переопределяет список
защищённых корней на переданные, не добавляет allowlist!)):
1. Попытка записи в защищённый корень через `open(p, "w")` внутри теста роняет этот тест с ошибкой guard, файл не
   изменился ни на байт.
2. Попытка записи через `Path.write_text`/`write_bytes`, `open(p, "a")`, `open(p, "r+")` отклоняется до изменения.
3. Попытка записи через `os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)` отклоняется.
4. Удаление (`os.remove`/`Path.unlink`), переименование/перемещение ИЗ защищённого корня (`os.rename`, `shutil.move`)
   и В защищённый корень (`shutil.move(tmp_file, protected_dst)`, `shutil.copy2(tmp_file, protected_dst)`) — всё
   отклоняется, исходные файлы целы.
5. `shutil.rmtree(protected_dir)` и `os.mkdir` в защищённом корне отклоняются.
6. Изменение `chmod`/`utime` в защищённом корне отклоняется.
7. Запись в защищённый runtime-home (`protected_home` в тесте) отклоняется, хотя `tmp_path` для обычных временных
   файлов и `HOME` тестовой сессии работает штатно.
8. **Главная проверка латча:** тест, который вызывает запись в защищённый путь внутри `try: ... except Exception:
   pass` и завершается `assert True`, ВСЁ РАВНО получает `failed` (exit code pytest != 0, JUnit содержит `failure`),
   и файл в защищённом корне не создан/не изменён.
9. Позднее нарушение (в `pytest_sessionfinish`/`pytest_unconfigure` модуля или session-scoped фикстуре после
   последнего теста) делает итоговый exit code pytest равным `1` (не `0`).
10. Легитимные записи НЕ блокируются: `tmp_path` (`write_text`, `mkdir`, `sqlite3.connect(tmp_path/"db.sqlite")`,
    `shutil.copy2` в `tmp_path`), создание `__pycache__`/`*.pyc` внутри тестовой временной папки, `.pytest_cache`
    в checkout (первый и повторный запуск pytest в checkout без ошибок guard, `pytest --collect-only` из checkout
    проходит с кодом 0 — проверка совместимости с `test_ci.py`).
11. `\\?\` extended path prefix к защищённому файлу на Windows (при `os.name == "nt"`, иначе параметризованная
    нормализация префикса через чистую функцию нормализации пути на всех ОС) не обходит запрет.
12. В xdist-режиме (`pytest -n 2` на изолированной копии) тест с нарушением в одном воркере делает общий прогон failed,
    а зелёные тесты в другом воркере не фейлятся ложно из-за чужого нарушения (изоляция нарушений между item'ами и
    воркерами!). Также вне-item нарушение в воркере переводит общий exit code в non-zero.
13. Штатный прогон существующего набора `tests/` с включённым guard не даёт ни одного нарушения guard: проверить
    специально `test_local_ci.py` (пишет в tmp fixture repos — разрешено), `test_harness_scripts.py`, `test_server.py`,
    `test_workbench.py`, `test_snapshots.py`, `test_gitflow.py` — если какой-то существующий тест реально писал в
    checkout (например `__pycache__` разрешён, `.pytest_cache` разрешён, но неожиданные `.coverage` или логи),
    зафиксировать факт и триаж: если это был скрытый дефект изоляции теста — исправить сам тест писать в `tmp_path`
    (с сохранением всех его assertions) и доложить в `Special Attention Required`.

## Часть B. Проверка и исполнение правила C6 (Pillow CI audit)

Реализация уже существует в `tools/ci/build.py` (`evaluate_pip_audit`, `audit_python`, `security`, константы
`PIP_AUDIT_EXCEPTION_*`) и покрыта тестами `tests/test_local_ci.py` (строки 1763–1976 и `test_pillow_exception_dense_fail_closed_matrix`).

Порядок в MC6:
1. Ничего не ослабляя, проверить текущий статус фида `pip-audit` ровно тем же штатным механизмом, который уже есть
   в `build.py` (`audit_python` — никаких новых сетевых запросов к другим источникам, никаких ручных curl к PyPI
   вне существующего потока `pip-audit`!):
   - Выполнить `security` стадию через реальный путь или вызвать `build.py --stage security` в изолированном окружении
     с временным `FREEHAND_HOME` и прочитать его JSON-результат и лог.
2. Сценарий B1 — в свежем отчёте `pip-audit` для `pillow==13.0.0` появился непустой `fix_versions` (известный патч)
   или есть более новая версия Pillow в разрешении `pip-audit`/`uv`:
   - Согласно правилу C6 («при известном патче перейти на него сразу, не ждать срока») обновить `pillow` в `pyproject.toml`
     (ограничение `>=<fixed_version>`) и `uv.lock` через `uv lock --upgrade-package pillow` (или `uv lock` после правки
     нижней границы) и `uv sync --locked --extra dev --group ci --python 3.13` для `.ci_cache/venv313` worktree.
   - Удалить временное исключение из `build.py` (упростить `evaluate_pip_audit` до строгого «любая уязвимость или
     skip_reason или несовпадение pins — fail», сохранив строгую проверку схемы JSON, отсутствия `skip_reason` и
     совпадения всех экспортированных lock pins!).
   - Существующие тесты Pillow-исключения в `tests/test_local_ci.py` (`:1763`, `:1858`, `:1907` и хелперы
     `_write_pillow_audit_report`, `_pillow_security_env`, `_approved_pillow_unit_report`) обновить под новый
     контракт «исключений нет»: вместо ожидания `warn` для CVE ожидать `fail` на любой найденной уязвимости
     (сохранив все проверки fail-closed на неполный JSON, дубликаты, несовпадение lock pins, `skip_reason`, `fixes`,
     ненулевой/нулевой exit code, сетевые ошибки!). Это законное изменение по условию самого контракта C6 (Архитектор
     явно предписал: «При появлении исправления в отчёте ... обновить Pillow и lock, проверить весь CI без исключения»).
     Все правки перечисленных старых тестов записать в реестр `Edited Pre-Existing Assertions` и итоговый отчёт.
   - Прогнать `security` реально (должно быть `ok` без `warn`) и весь `Full`/`Fast` CI.
3. Сценарий B2 — исправленной версии всё ещё нет (`fix_versions` пуст, exit 1 ровно на том же advisory) и текущее
   время строго раньше `2026-12-29T16:36:00Z`:
   - **Код и тесты C6 НЕ менять вообще.** Никакого продления дедлайна и никакого переписывания условий.
   - Зафиксировать в `CI_ISOLATION_TODO.md` дату/время проверки, вывод `security` (warn с дедлайном) и вердикт, что
     правило C6 действует до `2026-12-29T16:36:00Z` и сработает fail-closed автоматически при наступлении дедлайна.
   - В финальном отчёте Архитектору под `Special Attention Required` напомнить о дедлайне 29.12.2026 16:36 UTC (через
     6 дней от 23.12): после этого момента любой `Full` CI будет падать на `security` до обновления Pillow. Это важное
     операционное предупреждение Архитектору (не скрывать).
4. Сценарий B3 — текущее время уже >= `2026-12-29T16:36:00Z`: автоматический fail уже встроен — исполнить сценарий B1
   (обновление Pillow, если патч вышел; если патча до сих пор нет и дедлайн прошёл — `RESULT: BLOCKED` эскалация
   Архитектору, продление дедлайна запрещено без его явного решения).

## Границы модели угроз MC6 и триаж

- В модели: случайная запись Python-кода теста (включая ошибочно вычисленный путь, `Path(__file__)` без временной
  папки, унаследованный `HOME` до фикстур, `shutil.copy2`/`move`, `sqlite3`, `os.open` flags, перехваченное тестом
  исключение от попытки записи) в checkout или в настоящий `~/.freehand`.
- Вне модели (`Rejected`, не реализовывать и не переоткрывать в ревью):
  - same-OS-user hardlink/symlink TOCTOU гонки и подмена маршрутов родителей на 20 мс (не переносить `parent_routes.py`,
    administrative-share проверки и хэширование `\\<host>\<share>` из NotArtemonim);
  - перехват дочерних нативных процессов через DLL injection / Job Objects / OS sandbox / `sitecustomize` инъекции в
    все подпроцессы (выход за «не OS sandbox»);
  - детектор ссылок junction/reparse внутри `pytest` cleanup (не касается нашей задачи и выходит за изоляцию записей);
  - расширение C6 на другие CVE/пакеты, изменение срока C6, сетевые запросы к сторонним базам уязвимостей.

## Чеклист MC6

- [ ] Разведка завершённого кода MC1–MC5 (точки интеграции `pyproject.toml` `addopts`, `_make_fixture`, новые тесты).
- [ ] SWE safe реализует write-guard (`tools/ci/write_guard.py` + плагин, `pyproject.toml` `addopts`, поддержка
      фикстур и путей, минимум строк).
- [ ] Проверка отсутствия сбоев в существующих тестах с активным guard (точечно тяжёлые пишущие файлы тесты, затем
      полный Fast). Любые найденные реальные тестовые записи в checkout — фиксация следов/триаж и исправление теста
      писать в `tmp_path` без ослабления assertions.
- [ ] Кластерное ревью `Verifier safe` до `PASS` -> `git add` только кластера write-guard.
- [ ] Проверка C6 (B1/B2/B3 выше); при B1 — обновление Pillow/lock и адаптация существующих тестов `security`.
- [ ] Аудит `Verifier Pro` (DeepSeek) -> Тестирование (`Test Engineer` Kimi при `Kimi ∉ authors`, иначе
      `Test Engineer safe` DeepSeek) с `0` правками реализации -> Full Quality Gate -> staging -> `git write-tree`
      -> Финальная приёмка -> локальный коммит с проверкой `HEAD^{tree}`.
