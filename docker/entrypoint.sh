#!/bin/sh
# Start the virtual display the booking browser runs on, then exec whatever
# the container was started as: the service's uvicorn CMD, or the racer and
# observer jobs' `python -m app.*` command overrides. Chrome is headed
# (app/providers/browser.py) because Cloudflare's challenge on waldengolf.com
# never clears for headless Chromium - race report 2026-12-31.
Xvfb :99 -screen 0 1920x1080x24 -nolisten tcp -ac >/dev/null 2>&1 &
export DISPLAY=:99
exec "$@"
