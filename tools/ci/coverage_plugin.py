"""Measure the local CI pytest controller and its xdist workers only."""

import os

import pytest


_cov = None


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    """Start before collection. A failed tracer must fail the measured run."""
    global _cov
    data_file = os.environ.get("FREEHAND_CI_COV_DATA")
    source = os.environ.get("FREEHAND_CI_COV_SOURCE")
    if _cov is not None or not data_file or not source:
        return
    import coverage

    if hasattr(config, "workerinput") or not config.getoption(
        "numprocesses", default=0
    ):
        # * Nested pytest projects can replace PYTHONPATH and have their own source trees.
        # * Only the xdist controller needs to pass this plugin to child processes.
        plugins = os.environ.get("PYTEST_PLUGINS", "").split(",")
        remaining = [name for name in plugins if name and name != __name__]
        if remaining:
            os.environ["PYTEST_PLUGINS"] = ",".join(remaining)
        else:
            os.environ.pop("PYTEST_PLUGINS", None)
        os.environ.pop("FREEHAND_CI_COV_DATA")
        os.environ.pop("FREEHAND_CI_COV_SOURCE")

    tracer = coverage.Coverage(data_file=data_file, data_suffix=True, source=[source])
    tracer.start()
    _cov = tracer


def _save():
    global _cov
    if _cov is not None:
        tracer, _cov = _cov, None
        tracer.stop()
        tracer.save()


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session):
    # * xdist sends workerfinished before unconfigure. Flush before it can shut down the worker.
    if hasattr(session.config, "workerinput"):
        _save()


def pytest_unconfigure(config):
    """Flush the controller, serial runs, and workers that exit before session finish."""
    _save()
