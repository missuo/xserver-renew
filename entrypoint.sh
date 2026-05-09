#!/bin/bash
# Long-running entrypoint: run the renewal once on container start, then
# loop every $INTERVAL_SECONDS (default: 24 hours) between runs.
#
# The renewal script itself short-circuits in ~30 seconds when the VPS is
# more than 1 day from expiry, so a daily cadence is cheap and still
# guarantees we hit the renewal window.
set -u

INTERVAL_SECONDS=${INTERVAL_SECONDS:-86400}

run_once() {
  echo "============================================================"
  echo "$(date -u +'%Y-%m-%dT%H:%M:%SZ')  starting renewal run"
  echo "============================================================"
  # `|| true` so a single failure (network blip, transient browser
  # crash) doesn't kill the supervisor loop.
  xvfb-run -a --server-args='-screen 0 1280x900x24 -ac' \
    python /app/xserver-renew.py || true
}

run_once
while true; do
  echo ">>> next run in ${INTERVAL_SECONDS}s"
  sleep "${INTERVAL_SECONDS}"
  run_once
done
