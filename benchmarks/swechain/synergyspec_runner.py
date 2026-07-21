"""SWE-Chain agent wrapper for opencode + the synergyspec-selfevolving overlay.

Installed into a CUHK-ARISE/SWE-Chain checkout as agent/synergyspec.py by
install_adapter.py (see README.md). Subclasses the upstream OpenCodeRunner so
trajectory parsing, token accounting, session resume, and the hosts blacklist
all behave identically to the plain-opencode baseline — the ONLY deltas are:

  1. pinned toolchain versions (upstream installs `opencode-ai` unpinned;
     pinning is required for reproducible results),
  2. the SynergySpec overlay npm package installed at an exact version and
     initialized in /app,
  3. an optional synspec command flow (mode="synspec"); mode="direct" is
     byte-identical to the opencode baseline apart from the pins, which makes
     it the correct ablation control.

Select versions/mode via environment variables (the SWE-Chain runner has no
per-agent config plumbing):
  SSEVAL_SS_VERSION        (required for mode=synspec) overlay version, e.g. 2.1.2
  SSEVAL_OPENCODE_VERSION  (default 1.17.7)
  SSEVAL_MODE              direct | synspec   (default direct)
"""

import os
from typing import Any, Dict

from agent.opencode import OpenCodeRunner, CONTAINER_RULES_PATH
from generate.container import DockerContainer

OPENCODE_VERSION = os.environ.get("SSEVAL_OPENCODE_VERSION", "1.17.7")
SS_VERSION = os.environ.get("SSEVAL_SS_VERSION", "")
MODE = os.environ.get("SSEVAL_MODE", "direct")


class SynergySpecRunner(OpenCodeRunner):
    name = "SynergySpec"

    def setup_container(self, container: DockerContainer) -> None:
        print(f"  Setting up opencode@{OPENCODE_VERSION}"
              f" + synergyspec-selfevolving@{SS_VERSION or '<unset>'} (mode={MODE})...")
        if container.exec("which opencode", check=False).returncode != 0:
            container.exec(
                "apt-get update && "
                "apt-get install -y curl ca-certificates gnupg && "
                "curl -fsSL https://deb.nodesource.com/setup_20.x | bash - && "
                "apt-get install -y nodejs"
            )
        container.exec(f"npm install -g opencode-ai@{OPENCODE_VERSION}")
        if MODE == "synspec":
            if not SS_VERSION:
                raise RuntimeError("SSEVAL_MODE=synspec requires SSEVAL_SS_VERSION")
            container.exec(f"npm install -g synergyspec-selfevolving@{SS_VERSION}")
            # Record the installed tarball integrity for the run manifest.
            container.exec(
                "npm view synergyspec-selfevolving@"
                f"{SS_VERSION} dist.integrity > /app/.sseval-ss-integrity || true",
                check=False,
            )
        # Reuse the upstream wrapper's home/auth/rules/blacklist setup verbatim.
        container.exec(
            "mkdir -p /home/agent/.local/share/opencode /home/agent/.local/state/opencode"
        )
        from pathlib import Path
        auth_json = Path.home() / ".local" / "share" / "opencode" / "auth.json"
        if auth_json.exists():
            container.cp_to(str(auth_json), "/home/agent/.local/share/opencode/auth.json")
        from agent.opencode import RULES_PATH
        container.cp_to(str(RULES_PATH), CONTAINER_RULES_PATH)
        self.install_hosts_blacklist(container)
        if MODE == "synspec":
            container.exec(
                "cd /app && synergyspec-selfevolving init --tools opencode --force .",
                check=False,
            )
        container.exec(
            "chown -R agent:agent /home/agent/.local /app 2>/dev/null; true", check=False
        )

    def run(self, prompt: str, container: DockerContainer, live_log_path: str) -> Dict[str, Any]:
        if MODE != "synspec":
            return super().run(prompt, container, live_log_path)
        print(f"  Running {self.model} via SynergySpec (timeout {self.timeout}s)")
        cmd = [
            "docker", "exec",
            "-u", "agent",
            "-e", "HOME=/home/agent",
            "-e", f"OPENCODE_CONFIG={CONTAINER_RULES_PATH}",
            "-e", "SYNERGYSPEC_SELFEVOLVING_TELEMETRY=0",
            "-w", "/app",
            container.name,
            "opencode", "run",
            prompt,
            "--model", self.model,
            "--format", "json",
            "--agent", "build",
            # Fresh session -> propose; resumed session -> continue the workflow.
            "--command", "synspec-continue" if self.session_id else "synspec-propose",
        ]
        if self.session_id:
            cmd += ["--session", self.session_id]
        if self.effort:
            cmd += ["--variant", self.effort]
        return self.execute(cmd, live_log_path=live_log_path)
