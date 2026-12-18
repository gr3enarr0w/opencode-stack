#!/bin/sh
# Stage a clean local runtime before changing the active OpenCode installation.
set +x
set -eu
umask 077
root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
runtime="$root/runtime"
python=/Library/Frameworks/Python.framework/Versions/3.12/bin/python3
pg=/opt/homebrew/opt/postgresql@18/bin

"$python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); s.close()'
mkdir -p "$runtime"
pin() {
    "$python" -c 'import json, sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' \
        "$root/versions.json" "$1"
}

"$python" -B "$root/update_opencode.py"

install_python_service() {
    venv="$runtime/$1-venv"
    if [ ! -x "$venv/bin/python" ]; then
        uv venv --python "$python" "$venv"
    fi
    uv pip install --python "$venv/bin/python" "$(pin "$2")"
}
install_python_service litellm litellm_requirement
install_python_service laya laya_requirement

# Fetch only public model weights. The running classifier uses the same cache offline.
HF_HOME="$runtime/huggingface" "$runtime/laya-venv/bin/python" -I -c \
    'import laya; laya.load("convaiinnovations/laya", device="cpu")'

installed_postgres=$("$pg/postgres" --version | cut -d ' ' -f 3)
if [ "$installed_postgres" != "$(pin postgres_local)" ]; then
    printf '%s\n' "Expected PostgreSQL $(pin postgres_local), found $installed_postgres" >&2
    exit 1
fi
if [ ! -f "$runtime/postgres/PG_VERSION" ]; then
    "$pg/initdb" -D "$runtime/postgres" --auth-local=peer --auth-host=scram-sha-256
fi
