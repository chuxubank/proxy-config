#!/bin/sh
# socat runs this once per connection, including WebSocket upgrades.
set -eu
# The SSH session holds the directory lock while its socket is live.
# Ignore a stale socket left by an unclean SSH exit.
if [ -S /cdp/chrome.sock ] && ! flock -n -s 9 9</cdp; then
    exec socat STDIO UNIX-CONNECT:/cdp/chrome.sock
fi
# A pooled discovery connection can otherwise keep socket-proxyd busy indefinitely.
# Allow cold starts and account verification to finish without timing out manual login.
exec socat -T30 STDIO UNIX-CONNECT:/cdp/renew.sock
