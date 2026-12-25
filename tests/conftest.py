import argparse
import errno
import functools
import hashlib
import inspect
import os
from pathlib import Path
import shlex
import subprocess
import sys
import warnings
import webbrowser

import pytest


_WINDOW_GUARD = pytest.StashKey()
_WORKER_WINDOW_ERROR = pytest.StashKey()


def python_command(code, *args):
    """Run fixture code in Bash with the same interpreter as pytest, including on Git for Windows."""
    return shlex.join([Path(sys.executable).as_posix(), "-c", code, *args])


def symlink_or_skip(link, target, *, target_is_directory=False):
    """Skip only when Windows denies permission to create the actual fixture link."""
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as exc:
        if sys.platform == "win32" and (
            getattr(exc, "winerror", None) == 1314 or exc.errno in (errno.EACCES, errno.EPERM)
        ):
            pytest.skip("Windows denied symlink creation; enable Developer Mode or grant symlink privileges")
        raise


def _deny_external_launch(*args, **kwargs):
    # ! Never include URLs, filenames or authentication parameters in failure output.
    pytest.fail("Real browser and file launches are forbidden during tests", pytrace=False)


def _hidden_process_init(initialize):
    signature = inspect.signature(initialize)

    @functools.wraps(initialize)
    def hidden(*args, **kwargs):
        # * Bind positional arguments too. Keep a real, private console for signal and terminal tests.
        bound = signature.bind(*args, **kwargs)
        options = bound.arguments
        flags = options.get("creationflags", 0)
        if not flags & (subprocess.CREATE_NEW_CONSOLE | subprocess.DETACHED_PROCESS):
            options["creationflags"] = flags | subprocess.CREATE_NO_WINDOW
        startup = options.get("startupinfo")
        startup = startup.copy() if startup is not None else subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        options["startupinfo"] = startup
        return initialize(*bound.args, **bound.kwargs)

    return hidden


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    # * Cover collection, module fixtures and subprocess.run, including callers with no attached console.
    patch = pytest.MonkeyPatch()
    config.add_cleanup(patch.undo)
    patch.setattr(webbrowser, "open", _deny_external_launch)
    if hasattr(os, "startfile"):
        patch.setattr(os, "startfile", _deny_external_launch)
    if os.name == "nt":
        with pytest.MonkeyPatch.context() as imports:
            imports.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools" / "ci"))
            from windows_headless import Win32Desktop, WindowGuard

        patch.setattr(subprocess.Popen, "__init__", _hidden_process_init(subprocess.Popen.__init__))
        guard = WindowGuard(Win32Desktop())
        guard.start()
        config.stash[_WINDOW_GUARD] = guard
        config.add_cleanup(guard.stop)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    # * xdist propagates individual failed reports, but ignores a worker's final TESTS_FAILED status.
    if error is None and "freehand_window_error" in node.workeroutput:
        node.config.stash[_WORKER_WINDOW_ERROR] = node.workeroutput["freehand_window_error"]


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session):
    guard = session.config.stash.get(_WINDOW_GUARD, None)
    if guard is None:
        return
    from windows_headless import HeadlessError

    failure = session.config.stash.get(_WORKER_WINDOW_ERROR, None)
    try:
        guard.finish()
    except HeadlessError as exc:
        failure = str(exc)
    if failure is not None:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        if hasattr(session.config, "workeroutput"):
            session.config.workeroutput["freehand_window_error"] = failure
        reporter = session.config.pluginmanager.getplugin("terminalreporter")
        if reporter:
            reporter.write_sep("!", failure, red=True)
        else:
            print(failure, file=sys.stderr)


def shard(value):
    try:
        index, count = (int(part) for part in value.split("/"))
        if 1 <= index <= count:
            return index, count
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("shard must be INDEX/COUNT with 1 <= INDEX <= COUNT")


def pytest_addoption(parser):
    parser.addoption("--suite", choices=("all", "core", "browser"), default="all",
                     help="Run all tests, non-browser tests, or real-browser tests")
    parser.addoption("--shard", type=shard, help="Run one deterministic shard, e.g. 1/3")
    parser.addoption("--require-browser", action="store_true", help="Fail instead of skipping missing browser tests")


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    suite, partition = config.getoption("--suite"), config.getoption("--shard")
    selected, deselected = [], []
    for item in items:
        if sys.platform == "win32" and item.get_closest_marker("posix_only") is not None:
            item.add_marker(pytest.mark.skip(reason="POSIX-only semantics run in Linux CI"))
        if "chrome_binary" in item.fixturenames:
            item.add_marker(pytest.mark.browser)
        browser = item.get_closest_marker("browser") is not None
        keep = suite == "all" or browser == (suite == "browser")
        if keep and partition:
            index, count = partition
            bucket = int.from_bytes(hashlib.sha256(item.nodeid.encode()).digest()[:8], "big") % count
            keep = bucket == index - 1
        (selected if keep else deselected).append(item)
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = selected


@pytest.fixture
def chrome_binary():
    # The dependency follows a page fixture when another module imports or renames it.
    from test_web_e2e import _find_chrome
    chrome = _find_chrome()
    if not chrome:
        pytest.skip("Chrome/Chromium not installed")
    return chrome


def pytest_sessionstart(session):
    # A shell without job control starts a background job (`pytest &`) with SIGINT ignored, and every process the
    # tests start would inherit that: the tests that interrupt one would then wait for an exit that never comes.
    import signal
    if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
        signal.signal(signal.SIGINT, signal.default_int_handler)
    if session.config.getoption("--require-browser"):
        from test_web_e2e import _find_chrome
        if not _find_chrome():
            raise pytest.UsageError("UI tests require Chrome/Chromium. Install it or set FREEHAND_CHROME.")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    directory = os.environ.get("FREEHAND_UI_ARTIFACTS")
    if report.failed and directory:
        from test_web_e2e import CDPPage
        for index, page in enumerate(CDPPage.live):
            try:
                page.capture_failure(directory, f"{item.nodeid}-{index}")
            except Exception as error:
                warnings.warn(f"Could not capture UI failure artifacts: {type(error).__name__}")


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, tmp_path_factory, monkeypatch):
    """Keep personal skills and real sign-ins out of requests to fake servers."""
    profile = tmp_path_factory.mktemp("profile")
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    home = tmp_path / "freehand-home"
    monkeypatch.setenv("FREEHAND_HOME", str(home))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    for key in ("FREEHAND_SUBAGENT_ENVELOPE", "FREEHAND_SUBAGENT_DEPTH", "FREEHAND_DISABLE_SUBAGENT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("FREEHAND_AUTH_BASE", raising=False)
    for key in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "FREEHAND_COPILOT_PYTHON"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)      # tests talk to fake servers only
    # naming a session takes a model call of its own, which scripted fake servers do not expect; tests of it turn it on
    monkeypatch.setattr("freehand.session.auto_titles", lambda: False)
    # nor a model list fetched ahead of a picker (the tests of it turn it on); each test starts with none kept
    monkeypatch.setattr("freehand.model_catalog.WARM", False)
    monkeypatch.setattr("freehand.model_catalog._models_seen", {})
    return home
