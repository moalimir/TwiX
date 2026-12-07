"""Generate per-user launch agents for this checkout, without loading any service."""
import argparse
import plistlib
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def render(output: Path, root: Path = ROOT, logs: Path = Path.home() / "Library/Logs/TwiX",
           gateway: str | None = shutil.which("9router")):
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
    # Optional local 9Router LLM gateway (llm.gateway_url), when it is installed. launchd has no
    # shell PATH, and 9router runs through `env node`, so its own bin folder goes first.
    if gateway:
        bin_dir = str(Path(gateway).parent)
        job = {"Label": "local.twix.gateway", "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30,
               "ProgramArguments": [gateway, "--host", "127.0.0.1", "--port", "20128", "--no-browser", "--skip-update"],
               "EnvironmentVariables": {"PATH": f"{bin_dir}:/usr/bin:/bin"},
               "StandardOutPath": str(logs / "gateway.log"), "StandardErrorPath": str(logs / "gateway.log")}
        (output / "local.twix.gateway.plist").write_bytes(plistlib.dumps(job))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    render(parser.parse_args().output)
