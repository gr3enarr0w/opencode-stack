#!/bin/sh
set -eu
umask 077
root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
python=$(/bin/sh "$root/resolve-python.sh")
if [ -z "${AA_API_KEY:-}" ]; then
    service=${AA_KEYCHAIN_SERVICE:-artificial-analysis-api-key}
    account=${AA_KEYCHAIN_ACCOUNT:-$(/usr/bin/id -un)}
    keychain=${AA_KEYCHAIN_PATH:-"$HOME/Library/Keychains/login.keychain-db"}
    if ! AA_API_KEY=$(/usr/bin/security find-generic-password -s "$service" -a "$account" -w "$keychain" 2>/dev/null); then
        printf '%s\n' 'Could not read the Artificial Analysis API key from the login Keychain.' >&2
        exit 1
    fi
    export AA_API_KEY
fi
# Python.org builds may not have their optional certificate symlink installed.
if [ -z "${SSL_CERT_FILE:-}${SSL_CERT_DIR:-}" ] && [ -r /etc/ssl/cert.pem ]; then
    SSL_CERT_FILE=/etc/ssl/cert.pem
    export SSL_CERT_FILE
fi
if [ "${1:-}" = "--discover-only" ]; then
    exec "$python" -B \
        "$root/catalog.py" "$root/runtime/model-discovery.json" --discover-only \
        --discovery-baseline "$root/runtime/catalog.json" \
        --source-discovery "$root/runtime/model-discovery-sources.json"
fi
exec "$python" -B \
    "$root/catalog.py" "$root/runtime/catalog.json" --deployments "$root/deployments.json" \
    --enmaas-pricing "$root/enmaas-pricing.csv" --ranking-policy "$root/ranking-policy.json" \
    --free-tier-only --public-evidence "$root/public-benchmarks-2026-12-14.json" --external-benchmarks "$@"
