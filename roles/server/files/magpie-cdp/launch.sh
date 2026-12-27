#!/bin/sh
set -eu

# systemd passes the listening Unix socket on fd 3. Only the proxy inherits it.
# This headless browser handles renewal only. Each activation gets a clean profile.
profile="$RUNTIME_DIRECTORY/profile"
/usr/bin/chromium --headless --user-data-dir="$profile" \
    --remote-debugging-address=127.0.0.1 --remote-debugging-port=0 \
    --no-first-run --no-startup-window --no-default-browser-check \
    --disable-background-networking --disable-component-update \
    --disable-sync --disable-extensions --disable-gpu 3<&- >/dev/null 2>&1 &
browser=$!

# Queue the first HTTP request until Chrome is ready. Never log the debugger URL.
for _ in $(seq 1 150); do
    kill -0 "$browser" || exit 1
    if [ -s "$profile/DevToolsActivePort" ]; then
        port=$(head -n 1 "$profile/DevToolsActivePort")
        case "$port" in
            ''|*[!0-9]*) exit 1 ;;
        esac
        # systemd stops the remaining browser processes when this proxy exits.
        exec /usr/lib/systemd/systemd-socket-proxyd --exit-idle-time=60s "127.0.0.1:$port"
    fi
    sleep 0.05
done
echo "Chromium did not publish a debugging port" >&2
exit 1
