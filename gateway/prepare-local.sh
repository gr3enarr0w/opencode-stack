#!/bin/sh
# Stage a clean local runtime before changing the active OpenCode installation.
set +x
set -eu
umask 077
root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
runtime="$root/runtime"
python=$(/bin/sh "$root/resolve-python.sh")

pin() {
    "$python" -c 'import json, sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' \
        "$root/versions.json" "$1"
}
pg=$(/bin/sh "$root/resolve-postgres.sh" "$(pin postgres_local)") || { printf '%s\n' 'Pinned PostgreSQL executables unavailable.' >&2; exit 1; }
"$python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); s.close()'
mkdir -p "$runtime"

stage_services() {
    "$python" -B "$root/stage_launchagents.py" --gateway "$root" \
        --destination "$runtime/launchagents-stage" "$1"
}
stage_services --check

install_python_service() {
    venv="$runtime/$1-venv"
    if [ ! -x "$venv/bin/python" ]; then
        uv venv --python "$python" "$venv"
    fi
    requirement=$(pin "$2")
    shift 2
    uv pip install --python "$venv/bin/python" "$requirement" "$@"
}
install_python_service litellm litellm_requirement "$(pin prisma_requirement)"
# The proxy extra omits the Python database client used by the isolated CLI checks.
lite="$runtime/litellm-venv/bin"
schema=$("$lite/python" -c 'from importlib.metadata import distribution; print(distribution("litellm").locate_file("litellm/proxy/schema.prisma"))')
PATH="$lite:$PATH" CHECKPOINT_DISABLE=1 "$lite/python" -m prisma generate --schema "$schema"
OPENCODE_TEST_PG_BIN="$pg" "$lite/python" -B "$root/update_opencode.py"
install_python_service laya laya_requirement

# Fetch only public model weights. The running classifier uses the same cache offline.
HF_HOME="$runtime/huggingface" "$runtime/laya-venv/bin/python" -I -c \
    'import laya; laya.load("convaiinnovations/laya", device="cpu")'

if [ ! -f "$runtime/postgres/PG_VERSION" ]; then
    "$pg/initdb" -D "$runtime/postgres" --auth-local=peer --auth-host=scram-sha-256
fi

stage_services --reuse-matching
