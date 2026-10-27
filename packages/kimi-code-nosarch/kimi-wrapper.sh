#!/bin/sh
case "${1:-}" in
    upgrade|update)
        echo "kimi $1 is blocked: this install is managed by pacman (kimi-code-nosarch)." >&2
        echo "Upgrade or remove the package with pacman instead." >&2
        exit 1
        ;;
esac

export KIMI_CODE_NO_AUTO_UPDATE=1
exec /opt/kimi-code-nosarch/kimi "$@"
