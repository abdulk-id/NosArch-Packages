#!/bin/sh
case "${1:-}" in
    update)
        echo "kiro-cli update is blocked: this install is managed by pacman (kiro-cli-nosarch)." >&2
        echo "Update or remove the package with pacman instead." >&2
        exit 1
        ;;
esac

export KIRO_NO_AUTO_UPDATE=1
exec /opt/kiro-cli-nosarch/kiro-cli "$@"
