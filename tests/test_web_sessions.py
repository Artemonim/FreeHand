"""Exercise the shipped browser session loader with delayed requests and event streams, without a model API."""
from pathlib import Path
import shutil
import subprocess

import pytest

from freehand import server


@pytest.mark.parametrize("case", [
    "history_race", "project_race", "same_session_race", "stale_events", "clear_history", "clear_stream",
    "status_order", "stale_failure", "reconnect", "startup_navigation", "startup_menu",
    "parallel_user_echo", "duplicate_user_event", "user_history_overlap", "stopping_feedback",
    "superseded_abort", "chunked_replay_cancel", "failed_load_recovery", "sent_pics_leaks",
    "jobs_resync_pending_drain",
    "overview_stale_passive", "overview_passive_queued", "startup_overview_keep_and_user_navigation",
    "overview_poll_single_flight", "overview_events_coalesce", "overview_navigation_late",
    "overview_timeout_recovery", "overview_error_keeps_trailing",
])
def test_browser_session_switching(case):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    result = subprocess.run(
        [node, str(Path(__file__).with_name("web_sessions.js")), case,
         str(Path(server.__file__).parent / "web" / "app.js")],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "ok\n", "the session operation did not settle"
