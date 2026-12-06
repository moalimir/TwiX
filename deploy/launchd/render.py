"""Generate per-user launch agents for this checkout, without loading any service."""
import argparse
import plistlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def render(output: Path, root: Path = ROOT, logs: Path = Path.home() / "Library/Logs/TwiX"):
    output.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    for service in ("worker", "operator", "auditor", "dashboard"):
        label = f"local.twix.{service}"
        job = {"Label": label, "WorkingDirectory": str(root), "RunAtLoad": True,
               "ProgramArguments": [str(root / ".venv/bin/python"), "-m", f"services.{service}.main"],
               # Service logs go to stderr; stdout stays unlogged.
               "StandardErrorPath": str(logs / f"{service}.log")}
        if service == "auditor":
            job["StartInterval"] = 900
        else:
            job.update(KeepAlive=True, ThrottleInterval=10)
        (output / f"{label}.plist").write_bytes(plistlib.dumps(job))
    # Optional always-on browser: load it only after setting execution.browser.cdp_url.
    job = {"Label": "local.twix.browser", "WorkingDirectory": str(root), "RunAtLoad": True,
           "ProgramArguments": [str(root / ".venv/bin/python"), "scripts/browser_service.py"],
           "StandardErrorPath": str(logs / "browser.log"), "KeepAlive": True, "ThrottleInterval": 30}
    (output / "local.twix.browser.plist").write_bytes(plistlib.dumps(job))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    render(parser.parse_args().output)
