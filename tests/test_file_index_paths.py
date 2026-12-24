"""Git's path quoting must not become part of a file-completion suggestion."""
from __future__ import annotations

import subprocess

import pytest

from freehand.server import Hub


@pytest.mark.parametrize("name", [
    pytest.param('quoted"name.py', marks=pytest.mark.posix_only),
    pytest.param("back\\slash.py", marks=pytest.mark.posix_only),
    pytest.param("tab\tname.py", marks=pytest.mark.posix_only),
    pytest.param("line\nname.py", marks=pytest.mark.posix_only),
    "中文.py", "résumé.py",
])
@pytest.mark.parametrize("tracked", [False, True])
def test_the_browser_lists_and_finds_files_by_their_actual_names(tmp_path, name, tracked):
    # * Git quotes or escapes these names without NUL delimiters.
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / name).write_text("content")
    (tmp_path / "plain.py").write_text("content")
    if tracked:
        subprocess.run(["git", "add", "--", name, "plain.py"], cwd=tmp_path, check=True)
    hub = Hub(tmp_path)
    assert sorted(hub.files(tmp_path, "")) == sorted([name, "plain.py"])
    assert sorted(hub.files(tmp_path, ".py")) == sorted([name, "plain.py"])
    assert hub.files(tmp_path, name[:4]) == [name]
