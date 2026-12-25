"""`runlab serve`: the dashboard over http://127.0.0.1, with a Refresh button that syncs.

A page opened straight from disk cannot start a sync, so this small local server
serves ``data_dir/dashboard`` and adds two endpoints:

    GET  /api/status   {"running", "code", "started", "finished", "log"}
    GET  /api/today    readiness and ranked options computed now (see readiness/today.py)
    GET  /api/nutrition  food (live from FatSecret), burn, steps, maintenance (see nutrition.py)
    POST /api/sync     start `runlab sync` in the background (409 if one is running)

The sync runs as a child process (``python -m runlab --config <path> sync``), so it
behaves exactly like the command line, including the dashboard rebuild at the end.
Only loopback is bound; requests whose Host or Origin is not this server are refused,
so other websites cannot trigger a sync. ``extra_hosts`` adds names a trusted proxy
forwards with their own Host header, e.g. ``tailscale serve`` (``pc.tailnet.ts.net``).
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from datetime import datetime, timezone
from functools import partial
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

LOG_LIMIT = 20_000


class SyncJob:
    """One background sync at a time; keeps the output of the last one."""

    def __init__(self, command: list[str], cwd: Path):
        self.command, self.cwd = command, cwd
        self.lock = threading.Lock()
        self.state: dict[str, Any] = {"running": False, "code": None, "started": None, "finished": None, "log": ""}

    def status(self) -> dict[str, Any]:
        with self.lock:
            return dict(self.state)

    def start(self) -> bool:
        with self.lock:
            if self.state["running"]:
                return False
            self.state = {"running": True, "code": None, "started": _now(), "finished": None, "log": ""}
        threading.Thread(target=self._run, daemon=True).start()
        return True

    def _run(self) -> None:
        try:
            proc = subprocess.run(self.command, cwd=self.cwd, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace")
            code, log = proc.returncode, (proc.stdout + proc.stderr)
        except Exception as exc:                       # could not even start it
            code, log = 2, f"could not start sync: {exc}"
        with self.lock:
            self.state.update(running=False, code=code, finished=_now(), log=log[-LOG_LIMIT:])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Handler(SimpleHTTPRequestHandler):
    job: SyncJob
    allowed_hosts: set[str]
    today: Callable[[], dict[str, Any]] | None = None
    nutrition: Callable[[], dict[str, Any]] | None = None

    def log_message(self, fmt: str, *args) -> None:      # quiet: only API calls are worth seeing
        if self.path.startswith("/api/"):
            super().log_message(fmt, *args)

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _trusted(self) -> bool:
        if self.headers.get("Host", "") not in self.allowed_hosts:
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin.split("://", 1)[-1] in self.allowed_hosts

    def _json(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if not self._trusted():
            self._json(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
        elif self.path == "/api/status":
            self._json(HTTPStatus.OK, self.job.status())
        elif self.path in ("/api/today", "/api/nutrition"):
            compute = self.today if self.path == "/api/today" else self.nutrition
            if compute is None:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not available"})
                return
            try:
                self._json(HTTPStatus.OK, compute())
            except Exception as exc:                  # a model error must not take the server down
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"})
        else:
            super().do_GET()

    def do_HEAD(self) -> None:
        if self._trusted():
            super().do_HEAD()
        else:
            self._json(HTTPStatus.FORBIDDEN, {"error": "forbidden"})

    def do_POST(self) -> None:
        if not self._trusted() or self.headers.get("Origin") is None:
            self._json(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
        elif self.path == "/api/sync":
            started = self.job.start()
            self._json(HTTPStatus.ACCEPTED if started else HTTPStatus.CONFLICT, self.job.status())
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})


class _Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second `runlab serve` share the port silently, and
    # requests then land on either one. Fail instead, so a stale server is noticed.
    allow_reuse_address = sys.platform != "win32"


def make_server(directory: Path, config_path: Path, port: int = 8765, command: list[str] | None = None,
                today: Callable[[], dict[str, Any]] | None = None,
                nutrition: Callable[[], dict[str, Any]] | None = None,
                extra_hosts: list[str] | tuple[str, ...] = ()) -> ThreadingHTTPServer:
    """Server bound to 127.0.0.1; port 0 picks a free one."""
    job = SyncJob(command or [sys.executable, "-m", "runlab", "--config", str(config_path), "sync"],
                  cwd=config_path.parent)
    handler = type("RunlabHandler", (Handler,), {"job": job, "allowed_hosts": set(),
                                                 "today": staticmethod(today) if today else None,
                                                 "nutrition": staticmethod(nutrition) if nutrition else None})
    server = _Server(("127.0.0.1", port), partial(handler, directory=str(directory)))
    real = server.server_address[1]
    handler.allowed_hosts = {f"127.0.0.1:{real}", f"localhost:{real}", *(h.lower() for h in extra_hosts)}
    return server
