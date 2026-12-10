#!/bin/sh
set -eu
message="tg-smm BACKUP ALERT: ${1:-unknown-unit}; inspect systemctl status and journalctl; check backup age and free disk"
logger -p daemon.err -t tg-smm-backup -- "$message"
# Owner-provided executable may notify their existing monitoring channel.
# No credentials or external messaging integration is installed by this repository.
if [ -x /etc/tg-smm/backup-alert ]; then
    exec /etc/tg-smm/backup-alert "$message"
fi
printf '%s\n' "$message" >&2
