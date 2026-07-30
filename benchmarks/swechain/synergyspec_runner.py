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
     it the correct ablation control,
  4. ripgrep pre-seeded BEFORE the hosts blacklist: opencode lazily downloads
     rg from github at first use, which the blacklist blocks, silently
     breaking the grep/glob/skill tools for the whole session. Both modes get
     the fix (fair internal ablation), but runs predating it — and upstream
     opencode baselines — searched via bash fallbacks only.

Select versions/mode via environment variables (the SWE-Chain runner has no
per-agent config plumbing):
  SSEVAL_SS_VERSION        (required for mode=synspec) overlay version, e.g. 2.1.2
  SSEVAL_OPENCODE_VERSION  (default 1.17.7)
  SSEVAL_MODE              direct | synspec   (default direct)
"""

import json
import os
import shlex
import subprocess
import time
from typing import Any, Dict

from agent.opencode import OpenCodeRunner, CONTAINER_RULES_PATH
from generate.container import DockerContainer

OPENCODE_VERSION = os.environ.get("SSEVAL_OPENCODE_VERSION", "1.17.7")
SS_VERSION = os.environ.get("SSEVAL_SS_VERSION", "")
# Optional: absolute host path to an `npm pack` tarball of an UNPUBLISHED
# SynergySpec dev build. When set it is installed instead of the registry
# version; SS_VERSION should still name the tarball's version for manifests.
SS_TARBALL = os.environ.get("SSEVAL_SS_TARBALL", "")
MODE = os.environ.get("SSEVAL_MODE", "direct")
# Self-evolution learn lane (synspec mode only): after each step's build+fix
# succeeds, run durable-runner-evidence -> verify -> in-container episode.
# The policy lives in /app/.synergyspec-selfevolving and persists across steps
# within a chain (same container), so learning accumulates ALONG the chain.
WITH_LEARN = os.environ.get("SSEVAL_WITH_LEARN", "") not in ("", "0", "false", "False")
LEARN_RUNTESTS_TIMEOUT = int(os.environ.get("SSEVAL_LEARN_RUNTESTS_TIMEOUT", "900"))
LEARN_VERIFY_TIMEOUT = int(os.environ.get("SSEVAL_LEARN_VERIFY_TIMEOUT", "600"))
LEARN_EPISODE_TIMEOUT = int(os.environ.get("SSEVAL_LEARN_EPISODE_TIMEOUT", "600"))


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
        opencode_spec = shlex.quote(f"opencode-ai@{OPENCODE_VERSION}")
        container.exec(f"npm install -g {opencode_spec}")
        if MODE == "synspec":
            if not SS_VERSION:
                raise RuntimeError("SSEVAL_MODE=synspec requires SSEVAL_SS_VERSION")
            if SS_TARBALL:
                # Unpublished dev build: install from a local `npm pack` tarball
                # instead of the registry; integrity = the tarball's sha256.
                container.cp_to(SS_TARBALL, "/tmp/synergyspec-selfevolving.tgz")
                container.exec("npm install -g /tmp/synergyspec-selfevolving.tgz")
                container.exec(
                    "set -eu; "
                    "printf 'source=tarball\\n' > /app/.sseval-ss-integrity; "
                    "sha256sum /tmp/synergyspec-selfevolving.tgz "
                    ">> /app/.sseval-ss-integrity",
                )
            else:
                ss_spec = shlex.quote(
                    f"synergyspec-selfevolving@{SS_VERSION}")
                container.exec(f"npm install -g {ss_spec}")
                # The registry's integrity is part of run provenance. Setup
                # still has network access here, so inability to retrieve it is
                # an attestation failure rather than an ignorable warning.
                container.exec(
                    "set -eu; "
                    "printf 'source=registry\\n' "
                    "> /app/.sseval-ss-integrity; "
                    f"npm view {ss_spec} dist.integrity "
                    ">> /app/.sseval-ss-integrity",
                )

            # npm accepts a tarball whose internal package.json names a
            # different version. Refuse that mismatch before chain execution:
            # the declared version is the experiment's independent variable.
            declared = shlex.quote(SS_VERSION)
            container.exec(
                "set -eu; "
                "pkg=\"$(npm root -g)/synergyspec-selfevolving/package.json\"; "
                "[ -f \"$pkg\" ] || { "
                "echo 'synergyspec-selfevolving package.json missing' >&2; "
                "exit 1; }; "
                "installed=\"$(node -p "
                "'require(process.argv[1]).version' \"$pkg\")\"; "
                f"declared={declared}; "
                "if [ \"${installed%%+*}\" != \"${declared%%+*}\" ]; then "
                "echo \"installed SynergySpec $installed does not match "
                "declared $declared\" >&2; exit 1; fi; "
                "printf 'declared=%s\\ninstalled=%s\\n' "
                "\"$declared\" \"$installed\" "
                ">> /app/.sseval-ss-integrity",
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
        if MODE == "synspec" and WITH_LEARN:
            # The self-evolution episode's internal reward/critic/evolving
            # agents start opencode WITHOUT an explicit --model, so they read
            # the default model from the opencode config. The upstream deny
            # config pins none, so they fall back to opencode's built-in
            # default (a google model) with no auth -> "reward agent
            # invocation failed: User not found". Pin model + small_model to
            # the run model so every internal agent uses it too.
            container.exec(
                f"python3 - <<'PY'\n"
                f"import json\n"
                f"p = {CONTAINER_RULES_PATH!r}\n"
                f"d = json.load(open(p))\n"
                f"d['model'] = {self.model!r}\n"
                f"d['small_model'] = {self.model!r}\n"
                f"json.dump(d, open(p, 'w'), indent=2)\n"
                f"PY",
                check=False,
            )
        # opencode ships without ripgrep and lazily downloads it from
        # github.com at FIRST USE — which happens after install_hosts_blacklist
        # has nullrouted github, so every grep/glob/skill tool call fails for
        # the whole session ("ripgrep execution failed"). Pre-seed the exact
        # path its resolver expects while the network is still open. rg 15.1.0
        # is the version hardcoded in the opencode 1.17.7 bundle; re-verify if
        # SSEVAL_OPENCODE_VERSION changes. Note this also means the agent has
        # WORKING search tools, unlike an upstream opencode baseline run that
        # hits the lazy download against the blacklist — flag when comparing
        # against externally published SWE-Chain opencode numbers.
        container.exec(
            "mkdir -p /home/agent/.local/share/opencode/bin && "
            "curl -fsSL https://github.com/BurntSushi/ripgrep/releases/download/"
            "15.1.0/ripgrep-15.1.0-x86_64-unknown-linux-musl.tar.gz "
            "| tar -xz --strip-components=1 -C /home/agent/.local/share/opencode/bin "
            "ripgrep-15.1.0-x86_64-unknown-linux-musl/rg && "
            "chmod 755 /home/agent/.local/share/opencode/bin/rg && "
            "/home/agent/.local/share/opencode/bin/rg --version"
        )
        self.install_hosts_blacklist(container)
        if MODE == "synspec":
            container.exec(
                "cd /app && synergyspec-selfevolving init --tools opencode --force .",
                check=False,
            )
        container.exec(
            "chown -R agent:agent /home/agent/.local /app 2>/dev/null; true", check=False
        )

    def _is_auth_error(self, result: Dict[str, Any]) -> bool:
        """True if the failure looks like an opencode/OAuth token error. The
        message often lands in a trajectory error event (not result['error']),
        so scan both. Concurrent containers sharing one rotating refresh token
        can momentarily 401."""
        blob = str(result.get("error") or "")
        for ev in (result.get("trajectory") or []):
            try:
                blob += " " + json.dumps(ev)
            except Exception:
                pass
        low = blob.lower()
        return any(k in low for k in (
            "token refresh failed", "401", "unauthorized",
            "user not found", "invalid_grant"))

    def _recopy_auth(self, container: DockerContainer) -> None:
        from pathlib import Path
        auth_json = Path.home() / ".local" / "share" / "opencode" / "auth.json"
        if auth_json.exists():
            try:
                container.cp_to(str(auth_json),
                                "/home/agent/.local/share/opencode/auth.json")
                container.exec("chown agent:agent "
                               "/home/agent/.local/share/opencode/auth.json "
                               "2>/dev/null; true", check=False)
            except Exception:
                pass

    def _synspec_invoke(self, prompt, container, live_log_path):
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
            # Fresh session -> propose; resumed session -> apply. (SS >= 3.x:
            # once artifacts are complete, `synspec-continue` only reports
            # status and exits — implementation requires an explicit apply.)
            "--command", "synspec-apply" if self.session_id else "synspec-propose",
        ]
        if self.session_id:
            cmd += ["--session", self.session_id]
        if self.effort:
            cmd += ["--variant", self.effort]
        return self.execute(cmd, live_log_path=live_log_path)

    def run(self, prompt: str, container: DockerContainer, live_log_path: str) -> Dict[str, Any]:
        if MODE != "synspec":
            return super().run(prompt, container, live_log_path)
        fresh = not self.session_id
        result = self._synspec_invoke(prompt, container, live_log_path)
        # Retry ONCE on a transient auth/token error: re-copy the host
        # auth.json (which may carry a fresher token) and re-invoke. If this
        # call was a fresh propose, reset the session so the retry proposes
        # again rather than trying to apply a session that never started.
        if not result.get("success") and self._is_auth_error(result):
            print("  [auth] token error detected; re-copying auth.json and retrying once")
            self._recopy_auth(container)
            if fresh:
                self.session_id = None
            time.sleep(20)
            result = self._synspec_invoke(prompt, container, live_log_path)
        return result

    # ── self-evolution learn lane ─────────────────────────────────────────
    def _exec_timed(self, container: DockerContainer, cmd: str, timeout: int,
                    workdir: str = "/app") -> subprocess.CompletedProcess:
        """docker exec as the agent user with the opencode env, bounded by a
        timeout so a hung continuation cannot stall the whole chain."""
        env = (
            f"HOME=/home/agent OPENCODE_CONFIG={CONTAINER_RULES_PATH} "
            "SYNERGYSPEC_SELFEVOLVING_TELEMETRY=0 SYNERGYSPEC_TELEMETRY=0 DO_NOT_TRACK=1"
        )
        dc = ["docker", "exec", "-u", "agent", "-w", workdir,
              container.name, "bash", "-lc", f"{env} {cmd}"]
        try:
            return subprocess.run(dc, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            return subprocess.CompletedProcess(
                dc, 124, (e.stdout or "") if isinstance(e.stdout, str) else "",
                ((e.stderr or "") if isinstance(e.stderr, str) else "") + "\n[timeout]")

    def post_step_learn(self, container: DockerContainer, output_dir,
                        prev_version: str, next_version: str) -> Dict[str, Any]:
        """Run ONE self-evolution episode for the change just completed in this
        step: durable runner evidence -> verify -> episode. Best-effort — never
        raises into the step. Durable artifacts (evolution-result.json,
        learn-report.md) are copied out to <output_dir>/learn/. Returns the
        learn outcome dict; policy state stays in /app for the next step.
        """
        if MODE != "synspec" or not WITH_LEARN:
            return {"learn_outcome": "not-run"}
        sess = f"--session {self.session_id}" if self.session_id else "--continue"
        model = self.model
        # 1. durable runner evidence (SS >= 3.0.3 binds the episode objective to it)
        self._exec_timed(
            container,
            "opencode run 'Run /synspec-run-tests for the current change: "
            "execute the change tests via the SynergySpec runner so durable "
            "evidence (test-evidence/<ts>/runner-exit.json and a test-report.md "
            "linking it) is recorded under the change dir. Do not ask questions. "
            f"Do not use subagents.' --model {model} --agent build {sess} "
            "--command synspec-run-tests",
            LEARN_RUNTESTS_TIMEOUT)
        # 2. verify
        self._exec_timed(
            container,
            "opencode run 'Run /synspec-verify for the current change. Do not "
            "ask questions. Do not use subagents. Validate the durable runner "
            "evidence and write the verification report under the change dir.' "
            f"--model {model} --agent build {sess} --command synspec-verify",
            LEARN_VERIFY_TIMEOUT)
        # 3. discover the change dir that actually carries evidence (SS derives
        #    its own change name; never assume prev/next or a fixed string).
        disc = container.exec(
            "for d in /app/synergyspec-selfevolving/changes/*/ ; do "
            "if [ -f \"${d}verification-report.md\" ] || [ -f \"${d}test-report.md\" ] "
            "|| { [ -d \"${d}test-evidence\" ] && [ -n \"$(ls -A \"${d}test-evidence\" "
            "2>/dev/null)\" ]; }; then basename \"$d\" ; break ; fi ; done",
            user="agent", check=False)
        lines = [
            line for line in (disc.stdout or "").splitlines()
            if line.strip()
        ]
        change = lines[-1].strip() if lines else ""
        if not change:
            return {"learn_outcome": "abstained", "reason": "no verify evidence"}
        # 4. in-container self-evolution episode
        ep = self._exec_timed(
            container,
            "synergyspec-selfevolving self-evolution episode "
            f"--change {change} --harness opencode --no-dashboard",
            LEARN_EPISODE_TIMEOUT)
        out = (ep.stdout or "") + "\n" + (ep.stderr or "")
        outcome = "kept"
        if ep.returncode == 124:
            outcome = "timeout"
        elif ep.returncode != 0:
            outcome = "error"
        else:
            for line in out.splitlines():
                s = line.strip().lower()
                if s.startswith("decision:"):
                    tok = s.split(":", 1)[1].strip()
                    if tok.startswith("evolv") or tok.startswith("promot"):
                        outcome = "evolved"
                    elif tok.startswith("abstain"):
                        outcome = "abstained"
                    else:
                        outcome = "kept"
                    break
        # 5. copy durable learn artifacts out of the container (they live on
        #    /app, which is NOT bind-mounted, so they die with the container).
        try:
            from pathlib import Path
            dest = Path(output_dir) / "learn" / f"{prev_version}_to_{next_version}"
            dest.mkdir(parents=True, exist_ok=True)
            # Persist the episode's own stdout/stderr so an error outcome is
            # debuggable without container archaeology.
            (dest / "episode.log").write_text(out, encoding="utf-8", errors="replace")
            cdir = f"/app/synergyspec-selfevolving/changes/{change}"
            for fn in ("evolution-result.json", "learn-report.md",
                       "verification-report.md"):
                try:
                    container.cp_from(f"{cdir}/{fn}", str(dest / fn))
                except Exception:
                    pass
            (dest / "learn-outcome.txt").write_text(
                f"change={change}\noutcome={outcome}\nepisode_rc={ep.returncode}\n",
                encoding="utf-8")
        except Exception:
            pass
        return {"learn_outcome": outcome, "change": change}
