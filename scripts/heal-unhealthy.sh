#!/usr/bin/env bash
#
# BABA unhealthy-container watchdog.
#
# Docker marks a hard-hung service `unhealthy` when its health beat stops
# (event loop stuck in a libav call, a wedged NATS socket, …) but it does NOT
# auto-restart it — `restart: unless-stopped` only fires on process EXIT, not on
# an unhealthy healthcheck. This closes that gap: it restarts any `baba-*`
# container stuck `unhealthy`. Since the SHM readers now share a /dev/shm VOLUME
# (not the ingestor's IPC namespace / container id), a restart actually HEALS
# instead of failing with a stale-namespace exit 128/255.
#
# SAFETY — this deliberately keys off the container's EXISTING beat-based health:
#   * A container in `start_period` reports `starting`, NOT `unhealthy`, so a
#     detector doing a cold-start TensorRT engine build (its start_period is set
#     long enough to cover a live build) is never touched.
#   * Input-starvation (all cameras offline, upstream outage) does NOT stop the
#     beat — the services stay alive+idle+`healthy` — so a network outage does
#     NOT trigger a restart storm. Only a genuine internal hang does.
#   * A machine that has just come up starts every guest at once, and a
#     service's `start_period` is sized for a cold start on a quiet machine: on
#     28.12.2026, at load 133, eight services ran past theirs and each was
#     restarted once while still rising. For BOOT_GRACE_S after boot nothing is
#     restarted; a container still unhealthy after that is.
#   * Circuit breaker: after MAX_RESTARTS within WINDOW_S, it stops restarting a
#     still-unhealthy container and logs loudly — a hard, visible failure that
#     needs a human, instead of an infinite restart loop.
#
# Invoked every ~60s by baba-healwatch.timer. Logs to journald (tag baba-healwatch)
# and writes what it did to $BABA_STATE_HOST/api/healwatch.json on every tick:
# the api reads that file for the System page and the `baba.health` bus snapshot,
# so a container the breaker gave up on is seen by someone, not only by journald.
# The file's own timestamp is the watchdog's heartbeat — a stale file means the
# watchdog itself stopped.

set -euo pipefail

DEBOUNCE_S=180       # min seconds between restarts of the same container
WINDOW_S=1800        # circuit-breaker observation window (30 min)
MAX_RESTARTS=3       # give up after this many restarts within WINDOW_S
BOOT_GRACE_S=600     # after the machine comes up, leave the stack to rise
STATE_DIR=/run/baba-healwatch

# BABA_CHECKOUT_DIR: the systemd unit runs a root-owned copy outside the
# checkout, which still has to find .env and the state tier (see backup.sh).
CHECKOUT_DIR="${BABA_CHECKOUT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
envval() { [[ -f "$CHECKOUT_DIR/.env" ]] && sed -n "s/^$1=//p" "$CHECKOUT_DIR/.env" | tail -1; return 0; }
STATE_HOST="$(envval BABA_STATE_HOST)"; STATE_HOST="${STATE_HOST:-$CHECKOUT_DIR/state}"
REPORT="$STATE_HOST/api/healwatch.json"

mkdir -p "$STATE_DIR"
now=$(date +%s)
uptime_s=$(cut -d. -f1 /proc/uptime)

log() { logger -t baba-healwatch "$*"; }
iso() { date -u -d "@$1" +%Y-%m-%dT%H:%M:%SZ; }

# --- shared /dev/shm volume mode guard -------------------------------------
# The frame-ring volume must stay world-writable (1777) or the non-root
# ingestor can't create segments and the whole detection pipeline silently
# blinds (recording keeps working — the worst failure mode). docker 29.4.x
# drops the `o: mode=1777` volume option when the tmpfs REMOUNTS after its
# last consumer stops (size= survives, mode= is lost → root:755), so any full
# stack recreate or daemon restart can reintroduce it. The compose `storage-init`
# one-shot normalizes the mode on every `up`; this guard catches the paths
# where storage-init doesn't run (daemon restart auto-restarting the stack).
# Fixed upstream in docker 29.6.x — harmless no-op there.
shm_mp=$(docker volume inspect baba_baba-shm -f '{{.Mountpoint}}' 2>/dev/null || true)
if [ -n "$shm_mp" ] && mountpoint -q "$shm_mp" 2>/dev/null; then
    mode=$(stat -c '%a' "$shm_mp" 2>/dev/null || echo "")
    if [ -n "$mode" ] && [ "$mode" != "1777" ]; then
        chmod 1777 "$shm_mp" && log "fixed baba-shm volume mode ($mode -> 1777)"
    fi
fi
# ---------------------------------------------------------------------------

gave_up=" "
while read -r name; do
    [ -n "$name" ] || continue
    status=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$name" 2>/dev/null || echo none)
    [ "$status" = "unhealthy" ] || continue

    if [ "$uptime_s" -lt "$BOOT_GRACE_S" ]; then
        if [ ! -e "$STATE_DIR/rising/$name" ]; then
            mkdir -p "$STATE_DIR/rising"
            : > "$STATE_DIR/rising/$name"
            log "$name unhealthy ${uptime_s}s after boot — left to rise until ${BOOT_GRACE_S}s"
        fi
        continue
    fi

    state_file="$STATE_DIR/$name"
    # Load prior restart timestamps, keep only those inside the window.
    kept=""
    if [ -f "$state_file" ]; then
        read -ra stamps < "$state_file" || true
        for ts in "${stamps[@]}"; do
            [ $(( now - ts )) -lt "$WINDOW_S" ] && kept="$kept $ts"
        done
    fi
    # shellcheck disable=SC2086
    set -- $kept
    count=$#
    last=0
    [ "$count" -gt 0 ] && last=${!count}

    if [ "$count" -ge "$MAX_RESTARTS" ]; then
        # Circuit breaker: don't loop forever on an unrecoverable container.
        log "CIRCUIT-BREAKER: $name unhealthy after $count restarts in ${WINDOW_S}s — giving up, needs manual intervention"
        gave_up="$gave_up$name "
        continue
    fi
    if [ "$last" -ne 0 ] && [ $(( now - last )) -lt "$DEBOUNCE_S" ]; then
        continue   # restarted very recently; give it time to come up
    fi

    log "restarting unhealthy container $name (restart #$(( count + 1 )) in window)"
    # Record the attempt regardless of outcome so a persistently-FAILING
    # `docker restart` still counts toward the circuit breaker + debounce.
    # Recording only on success meant a hard restart failure never incremented
    # count → breaker never tripped, debounce never engaged → it retried every
    # tick forever with no backoff.
    echo "$kept $now" | tr -s ' ' > "$state_file"
    if docker restart "$name" >/dev/null 2>&1; then
        log "restarted $name"
    else
        log "FAILED to restart $name"
    fi
done < <(docker ps --filter 'name=baba-' --format '{{.Names}}' 2>/dev/null)

# --- report ----------------------------------------------------------------
# Every container with a restart inside the window, healthy again or not, so the
# System page shows a service that keeps falling over before the breaker trips.
entries=""
for state_file in "$STATE_DIR"/*; do
    [ -f "$state_file" ] || continue
    name=$(basename "$state_file")
    kept=""
    read -ra stamps < "$state_file" || true
    for ts in "${stamps[@]}"; do
        [ $(( now - ts )) -lt "$WINDOW_S" ] && kept="$kept $ts"
    done
    # shellcheck disable=SC2086
    set -- $kept
    if [ $# -eq 0 ]; then
        rm -f "$state_file"
        continue
    fi
    is_given_up=false
    case "$gave_up" in *" $name "*) is_given_up=true ;; esac
    entries="$entries${entries:+,}{\"name\":\"$name\",\"restarts\":$#,\"first_restart\":\"$(iso "$1")\",\"last_restart\":\"$(iso "${!#}")\",\"gave_up\":$is_given_up}"
done

if [ -d "$(dirname "$REPORT")" ]; then
    tmp="$REPORT.tmp"
    printf '{"at":"%s","window_s":%d,"max_restarts":%d,"containers":[%s]}\n' \
        "$(iso "$now")" "$WINDOW_S" "$MAX_RESTARTS" "$entries" > "$tmp"
    chmod 0644 "$tmp"
    mv -f "$tmp" "$REPORT"
else
    log "cannot report: $(dirname "$REPORT") does not exist (BABA_STATE_HOST=$STATE_HOST)"
fi
