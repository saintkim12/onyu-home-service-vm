#!/bin/sh
# Overlap check for runner.sh against really running processes (POSIX sh only).
# Usage: sh runner_overlap.sh /path/to/runner.sh
# Prints ok/FAIL lines and exits 1 if any check fails.
set -u
SRC=$1
T=$(mktemp -d) || exit 1
PIDS=""
FAILS=0
children_of() {
    for d in /proc/[0-9]*; do
        read -r _ _ _ pp _ 2>/dev/null < "$d/stat" || continue
        [ "$pp" = "$1" ] && echo "${d#/proc/}"
    done
    return 0
}
killtree() {
    for c in $(children_of "$1"); do killtree "$c"; done
    kill "$1" 2>/dev/null
}
cleanup() {
    for p in $PIDS; do killtree "$p"; done
    rm -rf "$T"
}
trap cleanup EXIT
pass() { echo "ok   $1"; }
fail() { echo "FAIL $1"; FAILS=$((FAILS + 1)); }

mkdir -p "$T/bin" "$T/home/.log"
for n in docker-volume-backup.sh restic-backup-immich.sh restic-sync-to-s3.sh; do
    cat > "$T/bin/$n" <<'FAKE'
#!/bin/sh
echo "[2026-12-25 05:00:00] ===== Backup Start =====" >> "$HOME/.log/docker-volume-backup-summary.log"
echo run >> "$HOME/.log/fake-runs"
sleep "${FAKE_SECONDS:-120}"
echo "[2026-12-25 05:00:09] ===== Backup End =====" >> "$HOME/.log/docker-volume-backup-summary.log"
FAKE
    chmod 755 "$T/bin/$n"
done
touch "$T/home/.log/docker-volume-backup-summary.log" "$T/home/.log/fake-runs"
sed "s#^BACKUP_SCRIPT=.*#BACKUP_SCRIPT=$T/bin/docker-volume-backup.sh#" "$SRC" > "$T/runner.sh"
RUNNER="$T/runner.sh"
export HOME="$T/home"

run_runner() { SSH_ORIGINAL_COMMAND="$1" sh "$RUNNER"; }
job_flag() { run_runner backup-status | sed -n "s/^=== $1 running=\([01]\)\$/\1/p"; }
runs_count() { wc -l < "$HOME/.log/fake-runs" | tr -d ' '; }
expect_flags() { # $1 = expected flag for volume, restic-immich and s3-sync
    [ "$(job_flag volume)" = "$1" ] && [ "$(job_flag restic-immich)" = "$1" ] && [ "$(job_flag s3-sync)" = "$1" ]
}

if expect_flags 0; then pass "idle: all three jobs report running=0"; else fail "idle flags"; fi

# Look-alikes that only mention the script names must not count as running.
tail -f "$T/bin/docker-volume-backup.sh" >/dev/null 2>&1 & PIDS="$PIDS $!"
tail -f "$HOME/.log/docker-volume-backup-summary.log" >/dev/null 2>&1 & PIDS="$PIDS $!"
sh -c "tail -f $T/bin/restic-backup-immich.sh" >/dev/null 2>&1 & PIDS="$PIDS $!"
sleep 1
if expect_flags 0; then pass "look-alikes (tail, sh -c tail) do not count"; else fail "look-alike matched"; fi

# Real runs in the three launch forms: shebang exec, sh <file>, cron-style sh -c <file>.
FAKE_SECONDS=120 "$T/bin/docker-volume-backup.sh" >/dev/null 2>&1 & VOL=$!; PIDS="$PIDS $VOL"
FAKE_SECONDS=120 sh "$T/bin/restic-backup-immich.sh" >/dev/null 2>&1 & IMM=$!; PIDS="$PIDS $IMM"
FAKE_SECONDS=120 sh -c "$T/bin/restic-sync-to-s3.sh" >/dev/null 2>&1 & S3=$!; PIDS="$PIDS $S3"
sleep 1
if expect_flags 1; then pass "running=1 for all three real runs"; else fail "running flags with real runs"; fi
if [ "$(job_flag volume)" = 1 ] && [ "$(job_flag s3-sync)" = 1 ]; then pass "per-job flags are independent"; else fail "per-job flags"; fi

# A backup-run during the existing volume run is refused and the script is not started.
before=$(runs_count)
out=$(FAKE_SECONDS=1 SSH_ORIGINAL_COMMAND=backup-run sh "$RUNNER" 2>&1); rc=$?
after=$(runs_count)
if [ "$rc" -ne 0 ] && [ "$before" = "$after" ]; then pass "backup-run refused during a real run (rc=$rc)"; else fail "backup-run started during a run: rc=$rc before=$before after=$after"; fi
case "$out" in *already*) pass "refusal message says already running" ;; *) fail "refusal message: $out" ;; esac

for p in "$VOL" "$IMM" "$S3"; do killtree "$p"; done
sleep 1
if expect_flags 0; then pass "after the runs end: running=0 again"; else fail "flags after runs ended"; fi

# With nothing running, backup-run starts the script and reports its verdict.
before=$(runs_count)
out=$(FAKE_SECONDS=1 SSH_ORIGINAL_COMMAND=backup-run sh "$RUNNER" 2>&1); rc=$?
after=$(runs_count)
if [ "$rc" -eq 0 ] && [ "$after" -eq $((before + 1)) ] && echo "$out" | grep -q 'result=success'; then
    pass "idle backup-run starts once and reports result=success"
else
    fail "idle backup-run: rc=$rc runs $before->$after out=$out"
fi

exit $FAILS