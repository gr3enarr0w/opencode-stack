#!/bin/sh
# Find an installed CPython without installing anything or importing project code.
set -eu

try_python() {
    case "$1" in /*) ;; *) return 1 ;; esac
    [ -f "$1" ] && [ -x "$1" ] || return 1
    version=$("$1" -I -S -B -c 'import sys; print(sys.implementation.name, *sys.version_info[:2])' 2>/dev/null) || return 1
    [ "$version" = "cpython 3 12" ] || return 1
    printf '%s\n' "$1"
}

if [ "${OPENCODE_STACK_PYTHON+x}" = x ]; then
    try_python "$OPENCODE_STACK_PYTHON" && exit 0
    echo "OPENCODE_STACK_PYTHON must be an absolute path to CPython 3.12." >&2
    exit 1
fi

try_python /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 && exit 0
# Split on colons only, ignoring relative PATH entries and shell globs.
set -f
old_ifs=$IFS
IFS=:
set -- ${PATH:-} /opt/homebrew/bin /usr/local/bin
IFS=$old_ifs
for directory in "$@"; do
    case "$directory" in /*) try_python "$directory/python3.12" && exit 0 ;; esac
done
# launchd may not have the interactive shell's PATH.
for directory in "$@" "${HOME:+$HOME/.local/bin}"; do
    case "$directory" in /*) uv="$directory/uv" ;; *) continue ;; esac
    [ -f "$uv" ] && [ -x "$uv" ] || continue
    if candidate=$("$uv" --no-cache --no-config python find --offline --no-python-downloads \
        --system 3.12 2>/dev/null) && try_python "$candidate"; then
        exit 0
    fi
done
echo "Install CPython 3.12 or set OPENCODE_STACK_PYTHON to its absolute path." >&2
exit 1
