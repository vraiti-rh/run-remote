#!/usr/bin/env bash
# Installs the idle SSH auto-stop hook (spec §8.9). run-remote runs it on
# every instance it builds an image on, after the definition's build.sh
# finishes and before the AMI is made (§8.6.5), so a build.sh does not
# install the hook. The boot service is also started at once, since the
# host has already booted.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "error: must run as root" >&2
    exit 1
fi

tee /usr/local/bin/ssh-session-hook.sh > /dev/null <<'SCRIPT'
#!/usr/bin/env bash
IDLE_TIMER_PID="/tmp/.idle-shutdown.pid"

# `who` only lists sessions with a tty, so it misses non-interactive ssh
# (e.g. a run-remote job's session). Count established connections to sshd
# instead, and only when the timer fires, so a session opened meanwhile
# (whose open_session raced the timer) still keeps the instance up.
ssh_connections() {
    ss -Htn state established '( sport = :22 )' | wc -l
}

# Checks every 15 minutes, and shuts the host down when a check finds no
# ssh connection.
idle_timer() {
    while sleep 900; do
        if [[ $(ssh_connections) -eq 0 ]]; then
            exec /usr/sbin/shutdown -h now
        fi
    done
}

timer_alive() {
    [[ -f "$IDLE_TIMER_PID" ]] && kill -0 "$(cat "$IDLE_TIMER_PID")" 2>/dev/null
}

# At boot, from idle-shutdown.service: a host that no ssh session ever
# reaches has a timer too.
if [[ "${1:-}" == "boot" ]]; then
    if ! timer_alive; then
        echo $$ > "$IDLE_TIMER_PID"
        idle_timer
    fi
    exit 0
fi

case "${PAM_TYPE:-}" in
    open_session)
        if [[ -f "$IDLE_TIMER_PID" ]]; then
            kill "$(cat "$IDLE_TIMER_PID")" 2>/dev/null
            rm -f "$IDLE_TIMER_PID"
        fi
        ;;
    close_session)
        # One timer at a time; it re-arms while connections remain.
        if ! timer_alive; then
            ( idle_timer ) > /dev/null 2>&1 &
            echo $! > "$IDLE_TIMER_PID"
            disown
        fi
        ;;
esac
SCRIPT
chmod +x /usr/local/bin/ssh-session-hook.sh

if ! grep -q 'ssh-session-hook' /etc/pam.d/sshd; then
    echo "session optional pam_exec.so /usr/local/bin/ssh-session-hook.sh" >> /etc/pam.d/sshd
fi

tee /etc/systemd/system/idle-shutdown.service > /dev/null <<'UNIT'
[Unit]
Description=Shut the host down when no ssh session reaches it
[Service]
Type=simple
ExecStart=/usr/local/bin/ssh-session-hook.sh boot
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now idle-shutdown.service
