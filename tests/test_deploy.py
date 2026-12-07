"""deploy/launchd: the generated launch agents. Writes plists to a temp folder; loads nothing.

Run standalone:  python tests/test_deploy.py
"""
from __future__ import annotations

import plistlib
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy.launchd.render import render  # noqa: E402


def test_launch_agents(tmp_path: Path) -> None:
    render(tmp_path / "a", root=Path("/opt/twix"), logs=tmp_path / "logs", gateway=None)
    assert sorted(p.stem for p in (tmp_path / "a").iterdir()) == [
        f"local.twix.{s}" for s in ("auditor", "browser", "dashboard", "operator", "worker")]

    render(tmp_path / "b", root=Path("/opt/twix"), logs=tmp_path / "logs", gateway="/n/bin/9router")
    job = plistlib.loads((tmp_path / "b" / "local.twix.gateway.plist").read_bytes())
    assert job["ProgramArguments"][:5] == ["/n/bin/9router", "--host", "127.0.0.1", "--port", "20128"]
    assert job["EnvironmentVariables"]["PATH"].startswith("/n/bin:")  # `env node` finds the same node


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        test_launch_agents(Path(d))
    print("deploy tests passed")
