#!/bin/sh
set +x
set -eu
umask 077
root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
runtime="$root/runtime"

managed_python() {
    _managed="$runtime/litellm-venv/bin/python"
    [ -f "$_managed" ] && [ -x "$_managed" ] || return 1
    printf '%s\n' "$_managed"
}

resolve_python() {
    if _python=$(/bin/sh "$root/resolve-python.sh" 2>/dev/null); then
        printf '%s\n' "$_python"
        return 0
    fi
    # launchd does not inherit shell-only discovery overrides such as
    # OPENCODE_STACK_PYTHON. Use the managed interpreter selected during setup.
    if [ "${OPENCODE_STACK_PYTHON+x}" != x ] && managed_python; then
        return 0
    fi
    /bin/sh "$root/resolve-python.sh" >/dev/null
}

case "$1" in
    broker)
        if [ "${OPENCODE_STACK_PROFILE+x}" = x ]; then
            printf '%s\n' 'The rollback broker does not use OPENCODE_STACK_PROFILE. Unset it and set OPENCODE_STACK_LEGACY=1 to use the tracked broker routes.' >&2
            exit 1
        fi
        if [ "${OPENCODE_STACK_LEGACY+x}" != x ] || [ "$OPENCODE_STACK_LEGACY" != 1 ]; then
            printf '%s\n' 'Set OPENCODE_STACK_LEGACY=1 to run the rollback broker with the tracked routes.' >&2
            exit 1
        fi
        : "${OPENCODE_BROKER_MONTHLY_BUDGET_USD:?Set OPENCODE_BROKER_MONTHLY_BUDGET_USD to the rollback broker monthly budget in USD}"
        export OPENCODE_BROKER_MONTHLY_BUDGET_USD
        python=$(resolve_python)
        ;;
    litellm)
        if [ "$#" -gt 2 ]; then
            printf '%s\n' 'Unexpected LiteLLM launcher arguments.' >&2
            exit 1
        fi
        listen_port=${2:-4412}
        case "$listen_port" in
            ''|*[!0-9]*) printf '%s\n' 'Invalid LiteLLM listen port.' >&2; exit 1 ;;
        esac
        if [ "${#listen_port}" -gt 5 ] || [ "$listen_port" -lt 1 ] || [ "$listen_port" -gt 65535 ]; then
            printf '%s\n' 'Invalid LiteLLM listen port.' >&2
            exit 1
        fi
        case "${OPENCODE_STACK_PROFILE+x}:${OPENCODE_STACK_LEGACY+x}" in
            x:x)
                printf '%s\n' 'Set only one of OPENCODE_STACK_PROFILE and OPENCODE_STACK_LEGACY.' >&2
                exit 1
                ;;
            x:)
                : "${OPENCODE_STACK_PROFILE:?Set OPENCODE_STACK_PROFILE to the path of a private provider profile JSON file}"
                case "$OPENCODE_STACK_PROFILE" in
                    -*) OPENCODE_STACK_PROFILE="./$OPENCODE_STACK_PROFILE" ;;
                esac
                ;;
            :x)
                if [ "$OPENCODE_STACK_LEGACY" != 1 ]; then
                    printf '%s\n' 'OPENCODE_STACK_LEGACY must be 1 when set. Unset it to use OPENCODE_STACK_PROFILE.' >&2
                    exit 1
                fi
                ;;
            :)
                printf '%s\n' 'Set OPENCODE_STACK_PROFILE to the path of a private provider profile JSON file (see docs/how-to/provider-profiles.md), or explicitly set OPENCODE_STACK_LEGACY=1 to use the tracked configuration.' >&2
                exit 1
                ;;
        esac
        ;;
esac
mkdir -p "$runtime"

case "$1" in
    postgres)
        if [ ! -f "$runtime/postgres/PG_VERSION" ]; then
            printf '%s\n' 'The dedicated PostgreSQL cluster needs initialization.' >&2
            exit 1
        fi
        python=$(resolve_python)
        version=$("$python" -c 'import json, sys; print(json.load(open(sys.argv[1]))["postgres_local"])' "$root/versions.json")
        pg=$(/bin/sh "$root/resolve-postgres.sh" "$version") || { printf '%s\n' 'Pinned PostgreSQL executables unavailable.' >&2; exit 1; }
        if [ "${LC_ALL+x}" != x ]; then
            export LC_ALL=C
        fi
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
        if [ "${OPENCODE_PAID_FALLBACK+x}" = x ]; then
            if [ "$OPENCODE_PAID_FALLBACK" != 1 ]; then
                printf '%s\n' 'OPENCODE_PAID_FALLBACK must be unset or set to 1.' >&2
                exit 1
            fi
            : "${OPENCODE_STACK_PROFILE:?Paid fallback requires OPENCODE_STACK_PROFILE}"
            : "${OPENCODE_ALLOWANCE_POLICY:?Paid fallback requires OPENCODE_ALLOWANCE_POLICY}"
        fi
        if [ "${OPENCODE_STACK_PROFILE+x}" = x ]; then
            # Regenerate on every launch. Never reuse a stale roster after preflight fails.
            stage=$(mktemp -d "$runtime/profile.XXXXXXXX")
            if [ "${OPENCODE_PAID_FALLBACK:-}" = 1 ]; then
                "$python" -B "$root/paid_fallback.py" "$OPENCODE_STACK_PROFILE" "$stage"
            else
                "$python" -B "$root/provider_profiles.py" --no-paid --recovery "$OPENCODE_STACK_PROFILE" "$stage"
                export STACK_RECOVERY_DIR="$runtime"
                if [ "${OPENCODE_ALLOWANCE_POLICY+x}" = x ]; then
                    : "${OPENCODE_ALLOWANCE_POLICY:?Allowance policy path must not be empty}"
                    "$python" -B "$root/allowance_profile.py" "$stage/litellm.json" "$stage/allowance-litellm.json"
                    mv "$stage/allowance-litellm.json" "$stage/litellm.json"
                fi
            fi
            if [ ! -s "$stage/litellm.json" ] || [ ! -s "$stage/opencode.json" ]; then
                printf '%s\n' 'Profile generation did not produce both configurations.' >&2
                exit 1
            fi
            config="$runtime/profile-litellm.json"
            mv "$stage/litellm.json" "$config"
            mv "$stage/opencode.json" "$runtime/profile-opencode.json"
            rmdir "$stage"
        else
            if [ "${OPENCODE_ALLOWANCE_POLICY+x}" = x ]; then
                printf '%s\n' 'Allowance policy requires OPENCODE_STACK_PROFILE.' >&2
                exit 1
            fi
            "$python" -B "$root/policy.py" "$config"
            if [ -n "${ENMAAS_KEYCHAIN_SERVICE:-}" ]; then
                : "${ENMAAS_KEYCHAIN_ACCOUNT:?EnMaaS Keychain account is unavailable}"
                : "${ENMAAS_KEYCHAIN_PATH:?EnMaaS Keychain path is unavailable}"
                ENMAAS_KEY=$(/usr/bin/security find-generic-password \
                    -s "$ENMAAS_KEYCHAIN_SERVICE" -a "$ENMAAS_KEYCHAIN_ACCOUNT" \
                    -w "$ENMAAS_KEYCHAIN_PATH")
                : "${ENMAAS_KEY:?EnMaaS Keychain item was empty}"
                export ENMAAS_KEY
            fi
        fi
        # MCP pagination needs an explicit salt. Keep the existing database encryption key.
        export LITELLM_SALT_KEY="${LITELLM_SALT_KEY:-$LITELLM_MASTER_KEY}"
        export PYTHONPATH="$root${PYTHONPATH:+:$PYTHONPATH}"
        if [ "${OPENCODE_RUN_PROVIDER_STATUS_SOCKET+x}" = x ]; then
            owned_stage=$(mktemp "$runtime/owned-provider.XXXXXXXX")
            "$python" -B "$root/owned_provider.py" configure "$config" "$owned_stage"
            config="$runtime/owned-provider-litellm.yaml"
            mv "$owned_stage" "$config"
            exec "$python" -B "$root/owned_provider.py" serve "$config" "$listen_port"
        fi
        exec "$runtime/litellm-venv/bin/litellm" --config "$config" \
            --host 127.0.0.1 --port "$listen_port"
        ;;
    broker)
        exec "$python" -B \
            "$root/broker.py" "$root/routes.json" "$runtime"
        ;;
    *) exit 64 ;;
esac
