"""Import the standalone Harbor runtime with only the Python standard library available."""

import importlib
import os
from pathlib import Path
import sys


def main() -> None:
    if sys.version_info < (3, 12) or not (sys.flags.isolated and sys.flags.no_site):
        raise SystemExit("Run with Python 3.12+ and -I -S to exclude site packages and PYTHONPATH")

    # * Harbor copies just this directory. Sibling imports must work without the installed freehand package.
    runtime = Path(__file__).resolve().parents[2] / "src/freehand/runtime"
    sys.path.insert(0, str(runtime))
    if not (runtime / "agent.py").is_file():
        raise SystemExit(f"Missing runtime entry point in {runtime}")
    for path in sorted(runtime.glob("*.py")):
        if path.stem == "winprocess" and os.name != "nt":
            continue
        importlib.import_module(path.stem)
    print("Runtime imports verified on Python", sys.version.split()[0])


if __name__ == "__main__":
    main()
