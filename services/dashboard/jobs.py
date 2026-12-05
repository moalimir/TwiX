"""One-shot read-side jobs the dashboard can start: a discovery cycle or an audit pass.

Each job runs the same CLI entry point in a child process, so it picks up saved
settings and never shares the dashboard's state. None of them dispatches: the
worker and auditor have no write path to X.
"""
from __future__ import annotations

import atexit
import os
import subprocess
import sys
import threading
from collections import deque
from datetime import datetime, timezone

from services.common.config import ROOT

COMMANDS = {
    "discovery": ("Discovery + drafting cycle", ["-m", "services.worker.main", "--once"]),
    "discovery_only": ("Discovery only (no drafting)", ["-m", "services.worker.main", "--discovery-only", "--once"]),
    "audit": ("Audit pass", ["-m", "services.auditor.main"]),
}
_lock = threading.Lock()
_jobs: dict[str, dict] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _pump(job: dict, proc: subprocess.Popen) -> None:
    for line in proc.stdout:
        job["output"].append(line.rstrip()[:400])
    job["exit_code"] = proc.wait()
    job["finished_at"] = _now()


def start(name: str) -> dict:
    label, args = COMMANDS[name]
    with _lock:
        job = _jobs.get(name)
        if job and job["exit_code"] is None:
            raise RuntimeError(f"{label} is already running")
        proc = subprocess.Popen([sys.executable, *args], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, text=True, env={**os.environ, "PYTHONUNBUFFERED": "1"})
        job = _jobs[name] = {"name": name, "label": label, "started_at": _now(), "finished_at": None,
                             "exit_code": None, "output": deque(maxlen=150), "proc": proc}
    threading.Thread(target=_pump, args=(job, proc), daemon=True).start()
    return status(name)


def stop(name: str) -> bool:
    with _lock:
        job = _jobs.get(name)
        if not job or job["exit_code"] is not None:
            return False
        job["proc"].terminate()
    return True


def status(name: str) -> dict:
    job = _jobs.get(name)
    if not job:
        return {"name": name, "label": COMMANDS[name][0], "running": False, "started_at": None,
                "finished_at": None, "exit_code": None, "output": []}
    return {"name": name, "label": job["label"], "running": job["exit_code"] is None,
            "started_at": job["started_at"], "finished_at": job["finished_at"],
            "exit_code": job["exit_code"], "output": list(job["output"])}


def all_status() -> list[dict]:
    return [status(name) for name in COMMANDS]


@atexit.register
def _stop_all() -> None:
    for name in list(_jobs):
        stop(name)
