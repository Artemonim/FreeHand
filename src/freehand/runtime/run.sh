#!/usr/bin/env bash
# * Only Harbor setup installs Python. Standalone sessions run with an existing compatible interpreter.
H="${FREEHAND_SESSION:-/freehand}"
cd "$H" || exit 2
mkdir -p log .state || exit 2

if [[ ${FREEHAND_PYTHON+x} ]]; then
    if [[ $FREEHAND_PYTHON != /* && $FREEHAND_PYTHON != [a-zA-Z]:[\\/]* ]]; then
        echo 'FREEHAND_PYTHON must be an absolute path to Python 3.12+' >&2
        exit 2
    fi
    candidates=("$FREEHAND_PYTHON")
else
    candidates=(python3 python3.12 python3.13 python3.14 python3.15)
    # * Windows venvs expose python.exe, and python3 can be a Microsoft Store alias.
    if [[ $OSTYPE == msys* || $OSTYPE == cygwin* ]]; then
        candidates=(python.exe "${candidates[@]}")
        if [[ -n ${VIRTUAL_ENV:-} ]]; then
            candidates=("$VIRTUAL_ENV/Scripts/python.exe" "${candidates[@]}")
        fi
    fi
fi
for python in "${candidates[@]}"; do
    valid=$("$python" -I -S -c 'import sys; print(sys.version_info >= (3, 12), end="")' 2>/dev/null) || continue
    if [[ $valid == True ]]; then
        exec "$python" src/agent.py 2>> log/stderr.log
    fi
done
echo 'Python 3.12+ is required. Check FREEHAND_PYTHON or PATH.' >&2
exit 2
