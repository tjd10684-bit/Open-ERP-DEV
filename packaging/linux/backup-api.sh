#!/bin/bash
# Privileged steps only. The database and Restic commands run as the unprivileged service user.
set -eu
PATH=/usr/bin:/bin
marker="${RUNTIME_DIRECTORY:?}/resume-api"
api=open-erp-api.service

require_stopped() {
    if [ "$(systemctl show -p ActiveState --value "$api")" != inactive ] ||
       [ "$(systemctl show -p Result --value "$api")" != success ]; then
        echo "The API did not stop cleanly or was restarted during capture." >&2
        exit 1
    fi
}

case "$1" in
    pause)
        state=$(systemctl show -p ActiveState --value "$api")
        case "$state" in
            active)
                mkdir "$marker"
                systemctl stop "$api"
                ;;
            inactive) ;;
            *) echo "Cannot pause the API in state $state." >&2; exit 1 ;;
        esac
        require_stopped
        ;;
    check-stopped) require_stopped ;;
    resume)
        if [ -d "$marker" ]; then
            systemctl start "$api"
            systemctl is-active --quiet "$api"
            rmdir "$marker"
        fi
        ;;
    *) echo "Expected pause, check-stopped or resume." >&2; exit 1 ;;
esac
