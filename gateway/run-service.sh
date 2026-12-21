#!/bin/sh
set +x
set -eu
umask 077
root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
runtime="$root/runtime"
if [ "$1" = broker ]; then
    python=$(/bin/sh "$root/resolve-python.sh")
fi
mkdir -p "$runtime"

case "$1" in
    postgres)
        if [ ! -f "$runtime/postgres/PG_VERSION" ]; then
            printf '%s\n' 'The dedicated PostgreSQL cluster needs initialization.' >&2
            exit 1
        fi
        python=$(/bin/sh "$root/resolve-python.sh")
        version=$("$python" -c 'import json, sys; print(json.load(open(sys.argv[1]))["postgres_local"])' "$root/versions.json")
        pg=$(/bin/sh "$root/resolve-postgres.sh" "$version") || { printf '%s\n' 'Pinned PostgreSQL executables unavailable.' >&2; exit 1; }
        exec "$pg/postgres" -D "$runtime/postgres" \
            -p 4414 -h 127.0.0.1 -k "$runtime"
        ;;
    laya)
        export LAYA_HOST=127.0.0.1 LAYA_PORT=4413 LAYA_MODELS=english LAYA_DEVICE=cpu
        export HF_HOME="$runtime/huggingface" HF_HUB_OFFLINE=1 LAYA_JEV_STRICT=1
        exec "$root/runtime/laya-venv/bin/laya-serve"
        ;;
    litellm)
        python="$runtime/litellm-venv/bin/python"
        config="$root/litellm.json"
        export LITELLM_LOCAL_MODEL_COST_MAP=True
        : "${LITELLM_MASTER_KEY:?LiteLLM master-key reference is unavailable}"
        : "${DATABASE_URL:?LiteLLM database connection reference is unavailable}"
        if [ "${OPENCODE_STACK_PROFILE+x}" = x ]; then
            : "${OPENCODE_STACK_PROFILE:?Profile path must not be empty}"
            # Regenerate on every launch. Never reuse a stale roster after preflight fails.
            stage=$(mktemp -d "$runtime/profile.XXXXXXXX")
            "$python" -B "$root/provider_profiles.py" --no-paid --recovery "$OPENCODE_STACK_PROFILE" "$stage"
            config="$runtime/profile-litellm.json"
            export STACK_RECOVERY_DIR="$runtime"
            mv "$stage/opencode.json" "$runtime/profile-opencode.json"
            if [ "${OPENCODE_ALLOWANCE_POLICY+x}" = x ]; then
                : "${OPENCODE_ALLOWANCE_POLICY:?Allowance policy path must not be empty}"
                "$python" -B "$root/allowance_profile.py" "$stage/litellm.json" "$stage/allowance-litellm.json"
                mv "$stage/allowance-litellm.json" "$config"
                rm "$stage/litellm.json"
            else
                mv "$stage/litellm.json" "$config"
            fi
            rmdir "$stage"
        else
            if [ "${OPENCODE_ALLOWANCE_POLICY+x}" = x ]; then
                printf '%s\n' 'Allowance policy requires OPENCODE_STACK_PROFILE.' >&2
                exit 1
            fi
            "$python" -B "$root/policy.py" "$config"
        fi
        if [ "${OPENCODE_STACK_PROFILE+x}" != x ] && [ -n "${ENMAAS_KEYCHAIN_SERVICE:-}" ]; then
            : "${ENMAAS_KEYCHAIN_ACCOUNT:?EnMaaS Keychain account is unavailable}"
            : "${ENMAAS_KEYCHAIN_PATH:?EnMaaS Keychain path is unavailable}"
            ENMAAS_KEY=$(/usr/bin/security find-generic-password \
                -s "$ENMAAS_KEYCHAIN_SERVICE" -a "$ENMAAS_KEYCHAIN_ACCOUNT" \
                -w "$ENMAAS_KEYCHAIN_PATH")
            : "${ENMAAS_KEY:?EnMaaS Keychain item was empty}"
            export ENMAAS_KEY
        fi
        # MCP pagination needs an explicit salt. Keep the existing database encryption key.
        export LITELLM_SALT_KEY="${LITELLM_SALT_KEY:-$LITELLM_MASTER_KEY}"
        export LITELLM_LOCAL_MODEL_COST_MAP=True
        export PYTHONPATH="$root${PYTHONPATH:+:$PYTHONPATH}"
        exec "$runtime/litellm-venv/bin/litellm" --config "$config" \
            --host 127.0.0.1 --port 4412
        ;;
    broker)
        exec "$python" -B \
            "$root/broker.py" "$root/routes.json" "$runtime"
        ;;
    *) exit 64 ;;
esac
