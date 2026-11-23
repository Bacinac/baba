# shellcheck shell=bash
# Host-side systemd units BABA runs beside its containers: the unhealthy-container
# watchdog and the scheduled DR backup. install.sh and deploy/remote.sh both
# source this, so a deploy refreshes the same units a fresh install writes; the
# units used to exist only in install.sh, and an instance installed before a
# change to them never saw it.
#
# Needs from the caller: SCRIPT_DIR (the checkout), ENV_FILE, as_root
# (preflight.sh), envgen_read (envgen.sh) and the c_* printers (colors.sh).
# Each configure_* returns non-zero when it could not write what .env asks for,
# having already said why; install.sh carries on (a host without sudo still
# runs BABA), a deploy stops on it.

# A root systemd unit that ExecStart's a script inside the operator-owned
# checkout lets any non-root user who can write that checkout run code AS ROOT
# on the next timer tick. So the executed copy must be root-owned and not
# writable by the operator: install it into a root-only directory and point the
# unit there. The checkout stays the source; this copy is refreshed on every
# install, upgrade and deploy, which are also the only paths that change the units.
BABA_ROOT_LIBDIR=/usr/local/lib/baba
install_root_script() {
    # $1 = path to the source script in the checkout. Echoes the installed path.
    local src="$1" dest
    dest="$BABA_ROOT_LIBDIR/$(basename "$1")"
    as_root install -d -m 0755 -o root -g root "$BABA_ROOT_LIBDIR" || return 1
    as_root install -m 0755 -o root -g root "$src" "$dest" || return 1
    printf '%s\n' "$dest"
}

_remove_timer() {  # $1 = unit name without suffix; turning a feature off must stop it
    [[ -f "/etc/systemd/system/$1.timer" ]] || return 0
    as_root systemctl disable --now "$1.timer" >/dev/null 2>&1 || true
    as_root rm -f "/etc/systemd/system/$1.timer" "/etc/systemd/system/$1.service"
    as_root systemctl daemon-reload 2>/dev/null || true
    c_ok "  $1.timer removed"
}

# Self-healing watchdog. Docker's `restart: unless-stopped` fires on process
# EXIT but NOT on an `unhealthy` healthcheck, so a hard-hung service (wedged
# event loop, stuck libav/NATS) stays up-but-unhealthy forever. This installs a
# tiny host-side systemd timer that restarts any baba-* container stuck
# `unhealthy` (see scripts/heal-unhealthy.sh). It's safe because the SHM readers
# share a /dev/shm VOLUME (a restart re-attaches cleanly instead of failing on a
# stale IPC namespace), it keys off the beat-based health only (never
# input-starvation, so a camera/network outage can't trigger a restart storm),
# and it has a circuit breaker. Opt out with BABA_HEALTH_WATCHDOG=0 in .env.
configure_health_watchdog() {
    local enabled heal_bin
    enabled=$(envgen_read "$ENV_FILE" BABA_HEALTH_WATCHDOG 2>/dev/null || echo "1")
    command -v systemctl >/dev/null 2>&1 || { c_warn "  health watchdog: no systemd — skipping."; return 0; }
    if [[ "$enabled" == "0" || "$enabled" == "false" ]]; then
        _remove_timer baba-healwatch
        return 0
    fi

    c_step "Installing baba-healwatch self-healing timer…"
    heal_bin=$(install_root_script "$SCRIPT_DIR/scripts/heal-unhealthy.sh") \
        || { c_warn "  Could not install the watchdog script (needs sudo) — skipping watchdog."; return 1; }
    if ! as_root tee /etc/systemd/system/baba-healwatch.service >/dev/null <<EOF
[Unit]
Description=BABA unhealthy-container watchdog (restarts hard-hung services)
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
Environment=BABA_CHECKOUT_DIR=$SCRIPT_DIR
ExecStart=$heal_bin
EOF
    then
        c_warn "  Could not write systemd unit (needs sudo) — skipping watchdog."
        return 1
    fi
    as_root tee /etc/systemd/system/baba-healwatch.timer >/dev/null <<'EOF'
[Unit]
Description=Run the BABA health watchdog every minute

[Timer]
OnBootSec=120s
OnUnitActiveSec=60s
AccuracySec=10s

[Install]
WantedBy=timers.target
EOF
    as_root systemctl daemon-reload 2>/dev/null
    if as_root systemctl enable --now baba-healwatch.timer 2>/dev/null; then
        c_ok "  baba-healwatch.timer active (restarts unhealthy baba-* containers)"
    else
        c_warn "  Could not enable timer — run: sudo systemctl enable --now baba-healwatch.timer"
        return 1
    fi
}

# Scheduled DR backup (scripts/backup.sh → pg_dump + the media nothing can
# regenerate). On by default: reference photos and scene crops exist nowhere
# else, and an opt-in schedule meant production ran for months without one.
# BABA_BACKUP_SCHEDULE is a systemd OnCalendar value (empty = daily); `off`
# removes the timer.
configure_backup_timer() {
    local sched backup_bin
    sched=$(envgen_read "$ENV_FILE" BABA_BACKUP_SCHEDULE 2>/dev/null || echo "")
    sched=${sched:-daily}
    command -v systemctl >/dev/null 2>&1 || { c_warn "  backup timer: no systemd — skipping."; return 0; }
    if [[ "$sched" == "off" ]]; then
        _remove_timer baba-backup
        return 0
    fi
    if command -v systemd-analyze >/dev/null 2>&1 && ! systemd-analyze calendar "$sched" >/dev/null 2>&1; then
        c_warn "  BABA_BACKUP_SCHEDULE='$sched' is not a systemd calendar expression — backup timer not installed."
        return 1
    fi

    c_step "Installing baba-backup timer (schedule: $sched)…"
    backup_bin=$(install_root_script "$SCRIPT_DIR/scripts/backup.sh") \
        || { c_warn "  Could not install the backup script (needs sudo) — skipping backup timer."; return 1; }
    if ! as_root tee /etc/systemd/system/baba-backup.service >/dev/null <<EOF
[Unit]
Description=BABA disaster-recovery backup (pg_dump + irreplaceable media)
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
Environment=BABA_CHECKOUT_DIR=$SCRIPT_DIR
ExecStart=$backup_bin
EOF
    then
        c_warn "  Could not write systemd unit (needs sudo) — skipping backup timer."
        return 1
    fi
    as_root tee /etc/systemd/system/baba-backup.timer >/dev/null <<EOF
[Unit]
Description=Run the BABA DR backup on schedule

[Timer]
OnCalendar=$sched
Persistent=true
AccuracySec=1min

[Install]
WantedBy=timers.target
EOF
    as_root systemctl daemon-reload 2>/dev/null
    if as_root systemctl enable --now baba-backup.timer 2>/dev/null; then
        c_ok "  baba-backup.timer active ($sched)"
    else
        c_warn "  Could not enable timer — run: sudo systemctl enable --now baba-backup.timer"
        return 1
    fi
}
