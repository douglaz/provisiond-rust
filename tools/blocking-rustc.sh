#!/bin/sh
# A receipt takes care of the normal stale path. Also refuse an unexpected
# compiler invocation when Cargo independently invalidates an artifact.
if [ -n "${PROVISIOND_BLOCKING_REFUSAL:-}" ]; then
    for arg do
        case $arg in
            --emit|--emit=*)
                : > "$PROVISIOND_BLOCKING_REFUSAL"
                exit 86
                ;;
        esac
    done
fi
exec "$@"
