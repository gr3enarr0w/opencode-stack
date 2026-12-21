#!/bin/sh

[ "$#" -eq 1 ] || exit 1
version=$1
case $version in
    ''|*[!0-9.]*|.*|*.|*..*) exit 1 ;;
esac
major=${version%%.*}

check_bin() {
    dir=$1
    case $dir in
        /*) ;;
        *) return 1 ;;
    esac

    for bin in postgres psql initdb; do
        exe=$dir/$bin
        [ -f "$exe" ] && [ -x "$exe" ] || return 1
        output=$("$exe" --version 2>/dev/null) || return 1
        case $output in
            "$bin (PostgreSQL) $version"|"$bin (PostgreSQL) $version "*) ;;
            *) return 1 ;;
        esac
    done

    printf '%s\n' "$dir"
}

if [ "${OPENCODE_STACK_POSTGRES_BIN+x}" = x ]; then
    [ -n "$OPENCODE_STACK_POSTGRES_BIN" ] || exit 1
    check_bin "$OPENCODE_STACK_POSTGRES_BIN" || exit 1
else
    check_bin "/opt/homebrew/opt/postgresql@$major/bin" ||
        check_bin "/usr/local/opt/postgresql@$major/bin" || exit 1
fi
