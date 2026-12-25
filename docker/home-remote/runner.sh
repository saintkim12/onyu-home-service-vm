#!/bin/sh
# home-remote runner: SSH forced command (installed via authorized_keys command=).
# Accepts exactly: status, backup-status, backup-run. Nothing from the client is evaluated.
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

BACKUP_SCRIPT=/usr/local/bin/docker-volume-backup.sh
LOGDIR="${HOME:-/nonexistent}/.log"
LOCKFILE="${HOME:-/nonexistent}/.home-remote-backup.pid"
SUMMARY="${HOME:-/nonexistent}/.log/docker-volume-backup-summary.log"
NL='
'

status_cmd() {
    mt=0; ma=0; st=0; sf=0
    while read -r k v _; do
        case "$k" in
            MemTotal:) mt=$v ;;
            MemAvailable:) ma=$v ;;
            SwapTotal:) st=$v ;;
            SwapFree:) sf=$v ;;
        esac
    done < /proc/meminfo
    read -r l1 l5 l15 _ < /proc/loadavg
    read -r up _ < /proc/uptime
    set -f
    set -- $(df -Pk / | tail -n 1)
    set +f
    pct=${5%\%}
    echo "mem_total_mb=$((mt / 1024))"
    echo "mem_avail_mb=$((ma / 1024))"
    echo "swap_total_mb=$((st / 1024))"
    echo "swap_used_mb=$(((st - sf) / 1024))"
    echo "disk_total_mb=$(($2 / 1024))"
    echo "disk_used_mb=$(($3 / 1024))"
    echo "disk_pct=$pct"
    echo "uptime_s=${up%.*}"
    echo "load1=$l1"
    echo "load5=$l5"
    echo "load15=$l15"
}

# True when process $1 (a /proc/<pid> dir) runs the script named $2: the script itself as
# argv[0] (shebang exec), or an sh/bash/dash/ash whose first argument, or -c command, is that
# script. Tools that only mention the name (tail, editors) and this runner do not match.
runs_script() {
    c=$(tr '\0' '\n' 2>/dev/null < "$1/cmdline") || return 1
    a0=${c%%"$NL"*}
    rest=${c#"$a0"}; rest=${rest#"$NL"}
    a1=${rest%%"$NL"*}
    rest=${rest#"$a1"}; rest=${rest#"$NL"}
    a2=${rest%%"$NL"*}
    [ "${a0##*/}" = "$2" ] && return 0
    case "${a0##*/}" in
        sh|bash|dash|ash) ;;
        *) return 1 ;;
    esac
    if [ "$a1" = "-c" ]; then
        [ "${a2%% *}" = "$a2" ] && [ "${a2##*/}" = "$2" ] && return 0
        return 1
    fi
    [ "${a1##*/}" = "$2" ] && return 0
    return 1
}

# Scans /proc directly (no pgrep), so it works on BusyBox and Debian alike.
is_running() {
    for d in /proc/[0-9]*; do
        [ "${d#/proc/}" = "$$" ] && continue
        runs_script "$d" "$1" && return 0
    done
    return 1
}

job_status() {
    echo "=== $1 running=$2"
    tail -n 400 "$LOGDIR/$3" 2>/dev/null
    return 0
}

backup_status() {
    r=0; is_running docker-volume-backup.sh && r=1
    job_status volume "$r" docker-volume-backup-summary.log
    r=0; is_running restic-backup-immich.sh && r=1
    job_status restic-immich "$r" restic-backup-immich-summary.log
    r=0; is_running restic-sync-to-s3.sh && r=1
    job_status s3-sync "$r" restic-sync-to-s3-summary.log
}

backup_run() {
    if is_running docker-volume-backup.sh; then
        echo "docker-volume-backup is already running" >&2
        exit 3
    fi
    if [ -f "$LOCKFILE" ] && kill -0 "$(cat "$LOCKFILE")" 2>/dev/null; then
        echo "backup-run lock held" >&2
        exit 3
    fi
    echo $$ > "$LOCKFILE"
    before=0
    [ -f "$SUMMARY" ] && before=$(wc -l < "$SUMMARY" | tr -d ' ')
    "$BACKUP_SCRIPT"
    rc=$?
    rm -f "$LOCKFILE"
    # The script exits 0 even when a step fails; the verdict is in the new summary lines.
    new=$(tail -n +$((before + 1)) "$SUMMARY" 2>/dev/null)
    result=incomplete
    printf '%s\n' "$new" | grep -q 'Backup End' && result=success
    printf '%s\n' "$new" | grep -q '!! ERROR' && result=failed
    [ "$rc" -eq 0 ] || result=failed
    echo "result=$result"
    [ "$result" = success ] && exit 0
    exit 1
}

case "${SSH_ORIGINAL_COMMAND-}" in
    status)
        status_cmd
        ;;
    backup-status)
        [ -x "$BACKUP_SCRIPT" ] || { echo "rejected: backup not available" >&2; exit 2; }
        backup_status
        ;;
    backup-run)
        [ -x "$BACKUP_SCRIPT" ] || { echo "rejected: backup not available" >&2; exit 2; }
        backup_run
        ;;
    *)
        echo "rejected" >&2
        exit 2
        ;;
esac
