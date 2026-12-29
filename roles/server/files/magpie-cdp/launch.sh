#!/bin/sh
set -eu

# Linux reports uptime with two fractional digits. Prefix them with 1 so
# shell arithmetic treats 08 and 09 as decimal, even on a busy cold start.
clock_ms() {
    IFS='. ' read -r seconds fraction _ < /proc/uptime
    now=$((seconds * 1000 + (1${fraction} - 100) * 10))
}

event() {
    printf 'magpie-cdp %s elapsed_ms=%d\n' "$1" "$((now - start))" >&2
}

clock_ms
start=$now
profile="$RUNTIME_DIRECTORY/profile"
# Only the proxy inherits systemd's listening socket on fd 3. systemd stops
# all remaining Chromium processes on either launcher failure or proxy exit.
/usr/bin/chromium --headless --user-data-dir="$profile" \
    --remote-debugging-address=127.0.0.1 --remote-debugging-port=0 \
    --no-first-run --no-startup-window --no-default-browser-check \
    --disable-background-networking --disable-component-update \
    --disable-sync --disable-extensions --disable-gpu 3<&- >/dev/null 2>&1 &
browser=$!

# Stay inside the caller's 18s discovery timeout. Require a complete first
# line before using the port. Never log DevToolsActivePort or the socket URL.
while :; do
    clock_ms
    if ! kill -0 "$browser" 2>/dev/null; then
        event startup_failed
        exit 1
    fi
    if [ "$((now - start))" -ge 17000 ]; then
        event startup_timeout
        exit 1
    fi
    if [ -s "$profile/DevToolsActivePort" ] && IFS= read -r port < "$profile/DevToolsActivePort"; then
        case "$port" in
            ''|0*|*[!0-9]*|??????*) event invalid_port; exit 1 ;;
        esac
        if [ "$port" -gt 65535 ]; then
            event invalid_port
            exit 1
        fi
        event port_published
        exec /usr/lib/systemd/systemd-socket-proxyd --exit-idle-time=60s "127.0.0.1:$port"
    fi
    sleep 0.1
done
