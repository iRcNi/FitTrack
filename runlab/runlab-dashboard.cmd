@echo off
rem Double-click to open the runlab dashboard with a working Refresh (sync) button.
rem If `runlab serve` is already running, just opens it in the browser.
rem With Tailscale installed, the dashboard is also reachable from your other devices
rem at the name listed under [server] allowed_hosts in config.toml.
cd /d "%~dp0"
curl.exe -s -o nul http://127.0.0.1:8765/api/status && (
  start "" http://127.0.0.1:8765/
  exit /b 0
)
where tailscale >nul 2>nul && tailscale serve --bg 8765 >nul
echo Starting runlab serve on http://127.0.0.1:8765 - keep this window open, close it to stop.
".venv\Scripts\python.exe" -m runlab --config config.toml serve
if errorlevel 1 pause
