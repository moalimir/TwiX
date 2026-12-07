"""One-shot jobs and scheduled services share per-pass locks, including after a crash."""
import asyncio
import multiprocessing
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.auditor import main as auditor
from services.common.locks import file_lock
from services.dashboard import jobs
from services.worker import main as worker


def _hold_pass(path, ready):
    with file_lock(path) as acquired:
        ready.send(acquired)
        ready.recv()


def test_pass_contention(tmp_path):
    discovery, audit = tmp_path / "discovery.lock", tmp_path / "audit.lock"
    paths = {"discovery": discovery, "discovery_only": discovery, "audit": audit}
    context = multiprocessing.get_context("spawn")
    for path in (discovery, audit):
        parent, child = context.Pipe()
        holder = context.Process(target=_hold_pass, args=(path, child))
        holder.start()
        child.close()
        try:
            assert parent.poll(5) and parent.recv()
            with (patch.dict(jobs.PASS_LOCKS, paths), patch.object(jobs.subprocess, "Popen") as launch,
                  patch.object(worker, "DISCOVERY_LOCK", discovery), patch.object(worker, "settings", return_value={}),
                  patch.object(worker.reader, "open_reader") as api, patch.object(auditor, "AUDIT_LOCK", audit),
                  patch.object(auditor, "settings", return_value={}), patch.object(auditor, "run_once") as audit_pass):
                for name, lock in paths.items():
                    if path != lock:
                        with file_lock(lock) as available:
                            assert available
                        continue
                    try:
                        jobs.start(name)
                    except RuntimeError as exc:
                        assert "already running" in str(exc)
                    else:
                        raise AssertionError(f"dashboard launched overlapping {name}")
                    run = auditor.run(False) if name == "audit" else worker.run(True, name == "discovery_only")
                    try:
                        asyncio.run(run)
                    except SystemExit as exc:
                        assert "already running" in str(exc)
                    else:
                        raise AssertionError(f"CLI admitted overlapping {name}")
                launch.assert_not_called()
                api.assert_not_called()
                audit_pass.assert_not_awaited()
        finally:
            holder.kill()
            holder.join(5)
            parent.close()
        with file_lock(path) as available:
            assert available, "crashed process must release its pass lock"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        test_pass_contention(Path(d))
    print("job lock tests passed")
