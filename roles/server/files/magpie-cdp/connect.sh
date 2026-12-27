#!/bin/sh
# socat runs this once per connection, including WebSocket upgrades.
set -eu
target=renew.sock
# The SSH session holds the directory lock while its socket is live.
# Ignore a stale socket left by an unclean SSH exit.
if [ -S /cdp/chrome.sock ] && ! flock -n -s 9 9</cdp; then
    target=chrome.sock
fi
exec socat STDIO "UNIX-CONNECT:/cdp/$target"
