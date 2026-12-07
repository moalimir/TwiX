"""One-shot read-side jobs the dashboard can start: a discovery cycle or an audit pass.

Each job runs the same CLI entry point in a child process, so it picks up saved
settings and never shares the dashboard's state. None of them dispatches: the
worker and auditor have no write path to X.
"""
from __future__ import annotations

import atexit
import json
import os
import re
import subprocess
import sys
import threading
from collections import deque
from datetime import datetime, timezone

from services.common import config
from services.common.config import ROOT
from services.common.locks import AUDIT_LOCK, DISCOVERY_LOCK, file_lock

COMMANDS = {
    "discovery": ("Discovery + drafting cycle", ["-m", "services.worker.main", "--once"]),
    "discovery_only": ("Discovery only (no drafting)", ["-m", "services.worker.main", "--discovery-only", "--once"]),
    "audit": ("Audit pass", ["-m", "services.auditor.main"]),
    # The browser write path's own Chrome profile: sign in by hand once, then check it any time.
    "browser_login": ("Sign in the primary (TwiX browser)", ["scripts/browser_adapter.py", "login"]),
    "browser_check": ("Check the primary (TwiX browser)", ["scripts/browser_adapter.py", "check"]),
    # Discovery burners each get their own Chrome profile: sign one in by hand, then check them all.
    "burner_login": ("Sign in a discovery burner", ["-m", "services.worker.reader", "login"]),
    "burner_check": ("Check the discovery burners", ["-m", "services.worker.reader", "check"]),
}
# Shown under each job's name, so a first-time operator knows what it does and what to expect.
HELP = {
    "discovery": "Reads X as a burner, stores new posts, and drafts replies for your review. Never posts.",
    "discovery_only": "Reads X as a burner and stores new posts. No drafting and no model calls. Never posts.",
    "audit": "Checks that recent sends are visible and still reaching people; pauses TwiX if not. Never posts.",
    "browser_login": "Opens the primary's TwiX Chrome window. Sign in by hand there within 10 minutes; "
                     "the job ends by itself once it sees the account.",
    "browser_check": "Opens the primary's TwiX Chrome profile in the background and reports who is signed in, "
                     "which X app it gets, and whether X's buttons still match. Never posts.",
    "burner_login": "Adds another burner: opens an empty Chrome window, signed out on purpose. Sign in by hand "
                    "within 10 minutes; the job ends by itself. Burners already signed in stay signed in.",
    "burner_check": "Opens each burner's Chrome profile in the background and reports who is signed in and which "
                    "X app it gets. Read-only.",
}
INTERACTIVE = {"browser_login", "burner_login"}  # they wait for the operator; stopping one loses the sign-in
PASS_LOCKS = {"discovery": DISCOVERY_LOCK, "discovery_only": DISCOVERY_LOCK, "audit": AUDIT_LOCK}
_lock = threading.Lock()
_jobs: dict[str, dict] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _pump(job: dict, proc: subprocess.Popen) -> None:
    for line in proc.stdout:
        job["output"].append(line.rstrip()[:400])
    job["exit_code"] = proc.wait()
    if job["name"] == "browser_login" and job["exit_code"] == 0:
        remember_primary(job["output"])
    job["finished_at"] = _now()


def remember_primary(output) -> None:
    """Save the handle a primary sign-in reports, unless one is set or it is a burner."""
    handles = []
    for line in output:
        try:
            handles.append(json.loads(line).get("username"))
        except (ValueError, AttributeError):  # log lines and non-object JSON
            pass
    handle = next((h for h in reversed(handles) if isinstance(h, str) and re.fullmatch(r"\w{1,15}", h)), None)
    if handle is None or (config.settings().get("discovery", {}).get("primary_handle") or "").strip("@ "):
        return
    from services.operator.health import burner_handles  # lazy: health imports the browser reader
    if handle.lower() in burner_handles():
        output.append(f"Not saved: @{handle} is a discovery burner, so it cannot be the primary")
        return
    data = config.local_overrides()
    data.setdefault("discovery", {})["primary_handle"] = handle
    config.save_overrides(data)
    output.append(f"Saved @{handle} as discovery.primary_handle")


def start(name: str) -> dict:
    label, args = COMMANDS[name]
    with _lock:
        pass_lock = PASS_LOCKS.get(name)
        for other, job in _jobs.items():
            same_pass = pass_lock is not None and pass_lock == PASS_LOCKS.get(other)
            if job["exit_code"] is None and (other == name or same_pass):
                raise RuntimeError(f"{job['label']} is already running")
        if pass_lock is not None:
            # Give the dashboard immediate feedback. The child takes the authoritative lock.
            with file_lock(pass_lock) as available:
                if not available:
                    raise RuntimeError(f"{label}: another pass is already running")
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


def outcome(code: int | None) -> str:
    """The exit code in plain words; the scripts' own codes are 3 (not sent) and 4 (pause)."""
    if code is None:
        return ""
    return {0: "Done.", -15: "Stopped: Stop was pressed or the dashboard closed. Nothing was saved from this run.",
            -9: "Killed before it finished.", 3: "Nothing was done; it is safe to run again later.",
            4: "Paused for safety: the last output line says why."}.get(code, "Failed: the last output line says why.")


def status(name: str) -> dict:
    job = _jobs.get(name)
    if not job:
        job = {"label": COMMANDS[name][0], "started_at": None, "finished_at": None, "exit_code": None, "output": []}
    return {"name": name, "label": job["label"], "running": "proc" in job and job["exit_code"] is None,
            "started_at": job["started_at"], "finished_at": job["finished_at"],
            "exit_code": job["exit_code"], "outcome": outcome(job["exit_code"]), "output": list(job["output"]),
            "help": HELP.get(name, ""), "interactive": name in INTERACTIVE}


def all_status() -> list[dict]:
    return [status(name) for name in COMMANDS]


@atexit.register
def _stop_all() -> None:
    for name in list(_jobs):
        stop(name)
