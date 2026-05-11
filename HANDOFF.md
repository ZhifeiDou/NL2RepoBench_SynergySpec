# Handoff: NL2RepoBench × SynergySpec Sweep

**Date paused:** 2026-05-11
**Reason for handoff:** transferring to another machine to continue the 208-task sweep
**Sweep status:** 24 / 208 task-runs complete, 184 pending

---

## TL;DR for the next Claude Code instance

You are picking up a partially-finished benchmark sweep. The user wants you to:

1. **Set up this project on the new machine** following the prereqs section below.
2. **Copy `result/*.json`, `workspaces/`, and `logs/`** from the original machine if you want resume parity — but resume only requires `result/*.json` (workspaces are regenerated).
3. **Run `python main.py`**. The runner auto-skips every task that already has a result JSON in `result/*.json` whose status is `completed` or `failed`. So the sweep continues from task 25.
4. **Do not modify the config or prompts** unless the user asks. The experimental contrast depends on them being identical across all 208 runs.
5. **Watch for hangs.** See "Known issue: stuck pytest" below — patch is on disk but the user has not validated it past the one task it would have caught.

The runner is **NL2RepoBench-with-Claude-Code**. We're evaluating the Claude Code agent CLI against a 104-task long-horizon repo generation benchmark, in two arms (baseline = vanilla, synergyspec = SynergySpec spec-driven workflow). Reference target: paper page 9 Table 3 reports Claude-Sonnet-4.5 + Claude Code averaging **46.2% overall** (Easy 64.5% / Medium 35.7% / Hard 23.1%).

---

## What this project is

```
C:\Users\Zhifei Dou\Desktop\NL2RepoBench_SynergySpec\
```

Original benchmark from the paper "NL2Repo-Bench: Towards Long-Horizon Repository Generation Evaluation of Coding Agents" (arxiv 2512.12730v2, PDF at repo root).

The repo ships with **only an OpenHands runner** (`openhands/openhands_app.py`). We added:

- `claude_code/__init__.py` — package marker
- `claude_code/prompts.py` — two prompt templates, one per arm
- `claude_code/claude_app.py` — Claude Code runner (workspace prep, optional `synergyspec init`, `claude` subprocess, post-process handoff, resume logic)
- `runner_dispatcher.py` — top-level dispatcher with per-task `runner`/`arm` selectors and startup CLI probes
- `main.py` — swapped from `start_openhands` → `start_batch`
- `scripts/setup_wsl.sh` — bootstrap for Ubuntu 24.04 WSL
- `scripts/summarize_results.py` — flat-table summary of `result/*.json`
- `synergyspec/changes/add-claude-code-runner/` — the full SynergySpec change that authored all of the above (proposal/usecases/specs/design/tasks)
- `readme.md` extended with "Claude Code Runner" section

The OpenHands path is preserved; if `config.json` entries omit `runner`/`arm` they default to `runner: "openhands"` (the original behavior).

---

## Architecture in one minute

Each task = one `claude` CLI subprocess run inside a per-task workspace, then post-processed by `openhands.post_processor.post_process_task` which builds a Docker image from the canonical test image and runs pytest in a container.

```
main.py
  → runner_dispatcher.start_batch(config)
       → probes claude --version, synergyspec --version
       → ThreadPoolExecutor (pool=1 sequential)
            → claude_code.claude_app.start_app(descriptor)
                 1. mkdir workspaces/<task>_<arm>/workspace
                 2. cp test_files/<task>/start.md → workspace/
                 3. IF arm == "synergyspec":
                       run "synergyspec init --tools claude --force" in workspace
                       (drops .claude/skills/ + synergyspec/ scaffolding)
                 4. spawn `claude -p --dangerously-skip-permissions --model sonnet`
                    feed prompt via stdin (from prompts.py)
                    captures stdout/stderr to claude_stdout.log / claude_stderr.log
                    wall-clock timeout from config (3600–4500s by tier)
                 5. invoke openhands.post_processor.post_process_task(...)
                       builds Dockerfile FROM ghcr.io/.../<task>:1.0 + COPY workspace
                       docker buildx build → unique python-test-<task>_<arm>:latest
                       container exec: pip install -e . && pytest tests
                       regex parses "(\d+) passed" / "(\d+) failed"
                 6. write result/<task>_<arm>.json with runner/arm tags
```

**Resume logic** is in `claude_code/claude_app.py` `start_app` — at the top, before workspace setup, it reads `result/<task>_<arm>.json` and if the prior status is `completed` or `failed`, it returns the prior envelope unchanged. To force re-run, delete that JSON.

---

## Prerequisites on the new machine

Same as `scripts/setup_wsl.sh`, plus credentials. Tested on Ubuntu 24.04 WSL2 inside Windows 11. If the new machine is native Linux, skip the WSL wrapping and run things directly.

```bash
# As root or via sudo
apt-get update
apt-get install -y docker.io docker-buildx python3 python3-pip python3-venv \
                   curl ca-certificates poppler-utils

usermod -aG docker "$USER"
service docker start         # or: systemctl enable --now docker on systemd hosts
docker buildx ls             # should show a "default" builder, running

# Node 20 LTS + Claude CLI + SynergySpec CLI
curl -fsSL https://deb.nodesource.com/setup_20.x | bash -
apt-get install -y nodejs
npm install -g @anthropic-ai/claude-code @zhifeidou/synergyspec
claude --version             # >= 2.x
synergyspec --version        # 1.1.1+
```

Then as the regular user, inside the project directory:

```bash
cd /path/to/NL2RepoBench_SynergySpec
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Verify imports & CLI discovery:

```bash
python scripts/probe_smoke.py
# expected: "claude probe: ok=True ..." and "synergyspec probe: ok=True ..."
```

### Claude authentication

The Claude CLI reads `~/.claude/.credentials.json` (or `ANTHROPIC_API_KEY` env var).

**On the source machine** this is a Claude.ai OAuth token (Pro/Max subscription). To move it:

```bash
# from source machine:
scp ~/.claude/.credentials.json user@newhost:~/.claude/.credentials.json
chmod 600 ~/.claude/.credentials.json   # on new host
```

Or have the user log in fresh on the new machine:

```bash
claude   # then type /login at the prompt
```

Or use a real API key (cleaner for sweeps — no Pro rate-limit):

```bash
export ANTHROPIC_API_KEY=sk-ant-api03-...   # add to ~/.bashrc
```

The runner exports `descriptor.sk` as `ANTHROPIC_API_KEY` to the subprocess if `sk` is set in the config entry, otherwise inherits the env / credentials file.

---

## Sweep progress as of pause

24 task-runs complete, 184 pending. All current results are baseline arm (except the two aiofiles smoke runs done earlier). The sweep paused mid-stable-baselines3_baseline.

| Task | Arm | Status | Pass/Total | Notes |
|---|---|---|---|---|
| aiofiles | baseline | completed | 210/202 | smoke; cap at 100% |
| aiofiles | synergyspec | completed | 206/202 | smoke; cap at 100% |
| autopep8 | baseline | completed | 563/564 | |
| bleach | baseline | failed | 0/448 | |
| boltons | baseline | completed | 178/423 | |
| boto | baseline | completed | 0/1014 | |
| cachier | baseline | failed | 135/180 | |
| cerberus | baseline | completed | 16/249 | |
| cookiecutter | baseline | completed | 154/381 | |
| dbutils | baseline | completed | 140/140 | 100% |
| deepdiff | baseline | completed | 961/970 | |
| deslib | baseline | completed | 156/532 | |
| fastapi-users | baseline | completed | 377/556 | |
| jinja | baseline | failed | 499/911 | |
| mootdx | baseline | completed | 34/85 | |
| more-itertools | baseline | error | 0/0 | needs investigation |
| pdfplumber-stable | baseline | completed | 74/171 | |
| pyjwt | baseline | completed | 0/299 | |
| pypinyin | baseline | completed | 964/985 | |
| python-pytest-cases | baseline | completed | 21/1372 | |
| rich-click | baseline | completed | 10/139 | |
| sortedcontainers | baseline | completed | 287/366 | |
| sqlparse | baseline | completed | 0/461 | hung; manually killed (see known issue) |
| stable-baselines3 | baseline | failed | 0/0 | partial; was running when sweep stopped |

Pending order (baseline first within each tier, then synergyspec, sequential pool=1):

- **Hard baseline remaining (8 tasks)**: structlog, synthetic, tqdm, tsfresh, unidecode, verifiers, wifiphisher, wsgidav, xlrd, ydata-profiling (stable-baselines3 will re-run because it's marked `failed` only because the user pause SIGTERM'd mid-claude — the resume logic will short-circuit it; to actually re-run delete `result/stable-baselines3_baseline.json`)
- **Hard synergyspec (32 tasks)**
- **Medium baseline (46 tasks, aiofiles will skip via resume)**
- **Medium synergyspec (46 tasks, aiofiles will skip)**
- **Easy baseline (26 tasks)**
- **Easy synergyspec (26 tasks)**

Total remaining if you also re-run stable-baselines3_baseline: 185 runs.

---

## How to resume on the new machine

After the prereqs are installed and credentials are in place:

```bash
cd /path/to/NL2RepoBench_SynergySpec
source .venv/bin/activate

# Optional: re-run stable-baselines3 baseline (currently has status: failed because of pause)
rm -f result/stable-baselines3_baseline.json

# Start (auto-skips the 24 already-done tasks)
python main.py 2>&1 | tee result/full_sweep.log
```

To monitor live in another shell:

```bash
tail -f result/full_sweep.log
ls result/*.json | wc -l                # progress counter / 208
python scripts/summarize_results.py     # table of scores
```

To stop cleanly: `pkill -f 'python main.py'`. To force-rerun a single task: delete its `result/<task>_<arm>.json`.

If the user is running both arms on a Claude.ai subscription, expect rate-limit pauses every ~5 hours. The runner does NOT auto-retry on rate limit; throttled tasks land with `status: "failed"` and empty pytest output. Delete those result JSONs and re-run to retry them.

---

## Known issue: stuck pytest infinite loops

**What happened during this run:** the agent generated code for `sqlparse` that had an infinite loop. `pytest` ran one core at 100% for 38 minutes without producing output. The post-processor's `execute_command_in_container` has no timeout, so the whole sweep stalled. I killed pytest manually with `docker exec python-test-sqlparse_baseline pkill -9 pytest`. The post-processor then recorded `0/461 passed` and advanced.

**The fix is committed to disk but not validated:** `openhands/post_processor.py` `run_test_commands` now wraps pytest commands with `timeout --signal=SIGTERM --kill-after=30 1800 pytest …`. Any pytest invocation that runs longer than 30 min is SIGTERM'd then SIGKILL'd. Non-pytest commands (pip install, echo, etc.) are not wrapped.

**Caveat for the next agent**: I don't know if `timeout` is present in every per-task GHCR base image. Most Linux images include it (it's part of coreutils), but if one task's image doesn't, the wrapped command will fail with `exec: "timeout": executable file not found`. If you see that error on multiple tasks, edit `openhands/post_processor.py` to make the wrapping conditional or use a Python wall-clock fallback in the runner.

**If a hang happens anyway**, the manual unblock procedure is:

```bash
docker ps                                                 # find the stuck python-test-<task>_<arm>
docker exec <container_name> pkill -9 pytest             # kills hung pytest inside
# the post-processor's exec wrapper will then return with exit code != 0
# and the sweep will advance to the next task automatically
```

---

## Config & prompt details (DO NOT change without asking the user)

`config.json` has 6 `startPro` entries: Hard/baseline, Hard/synergyspec, Medium/baseline, Medium/synergyspec, Easy/baseline, Easy/synergyspec. Each entry uses:

```json
{
  "moduleName": "sonnet",            // CLI alias → latest Sonnet (4.6/4.7), not literally 4.5
  "runner": "claude_code",
  "arm": "baseline" | "synergyspec",
  "claude_timeout_seconds": 4500     // Hard=4500, Medium=3600, Easy=2400
}
```

The user's real config (pre-sweep) is backed up at `config.json.realbak`. **Do not commit the sweep config back to that file.**

**Prompts** live in `claude_code/prompts.py`:
- `baseline_prompt(start_md_filename)` — single-shot implementation instruction, deliberately close to the OpenHands runner's existing prompt for fairness.
- `synergyspec_prompt(start_md_filename)` — instructs the agent to run `/synspec:propose` then `/synspec:apply`, with explicit constraint that source code must live at the workspace root (NOT inside `synergyspec/changes/`).

The user has expressed concern that these prompts are mine, not standard from the paper. The paper does NOT publish its Claude Code prompts. If a more rigorous comparison is needed later, replace `baseline_prompt` with the OpenHands prompt verbatim from `openhands/openhands_app.py:201`.

---

## Files that matter

**Generated by the sweep:**
- `result/<task>_<arm>.json` — canonical scoring artifact (24 files now).
- `result/full_sweep.log` — colorized live log (~10 MB so far).
- `workspaces/<task>_<arm>/workspace/` — agent's generated code (zipped before scoring).
- `workspaces/<task>_<arm>/workspace.zip` — what the post-processor builds the test image on.
- `workspaces/<task>_<arm>/claude_stdout.log`, `claude_stderr.log` — raw agent output.
- `workspaces/<task>_<arm>/log.log` — per-task post-processor log.
- `logs/application.log` — rotating root logger.

**Generated by us during smoke + Hard tier:**
- Docker images: 32+ `ghcr.io/multimodal-art-projection/nl2repobench/<task>:1.0` base images, plus per-task `python-test-<task>_<arm>:latest`. Watch storage — see "Storage" below.

**Source files we wrote:**
- `claude_code/{__init__,prompts,claude_app}.py`
- `runner_dispatcher.py`
- `scripts/{setup_wsl.sh,probe_smoke.py,summarize_results.py}`
- `synergyspec/changes/add-claude-code-runner/{proposal,usecases,design,tasks}.md`
- `synergyspec/changes/add-claude-code-runner/specs/{claude-code-runner,runner-arm-selection}/spec.md`
- `HANDOFF.md` (this file)

**Source files we modified:**
- `main.py` — `start_openhands` → `start_batch`.
- `readme.md` — added "Claude Code Runner" section.
- `openhands/post_processor.py` — wrapped pytest commands with `timeout`.
- `claude_code/claude_app.py` — added resume logic at start of `start_app`.

---

## Storage during the sweep

| Item | ~Size |
|---|---|
| One workspace directory | 300 KB – 1.2 MB |
| One result JSON | ~10 KB |
| One canonical test image (GHCR) | 400 MB – 1 GB raw, much less after layer dedup |
| Docker build cache | grows ~200 MB per ~3 tasks |

**Total at full sweep (208 runs):** project files ~500 MB; Docker images + cache ~15–25 GB. Source machine had 25 GB free on C: when paused — verify the new machine has at least 30 GB free.

**Safe pruning during the sweep** (won't kill any running container):

```bash
sudo docker system prune -af --filter 'until=1h'
sudo docker builder prune -af
```

Run every 12–24 hours.

---

## What the user has asked for, in priority order

1. **Run all 208 tasks (Hard → Medium → Easy, baseline first then synergyspec within each tier).**
2. **Use the subscription auth** unless the user changes their mind. Accept rate-limit throttling — don't introduce retries.
3. **Don't change prompts or config without permission.**
4. **Surface, don't silently skip, hangs and errors.**

---

## What this run is for

The user is comparing two arms (baseline = vanilla Claude Code, synergyspec = Claude Code + SynergySpec spec-driven workflow) on the same agent backbone, to measure SynergySpec's contribution on a long-horizon repo-generation benchmark. The expected final output is a paired-score table (one row per task, columns: baseline%, synergyspec%, delta).

The published reference from the paper (Claude-Sonnet-4.5 + Claude Code, all 104 tasks): **Overall 46.2%, Easy 64.5%, Medium 35.7%, Hard 23.1%** (page 9, Table 3). Our baseline arm should land in roughly that ballpark if Sonnet 4.6/4.7 is comparable to 4.5 — if it's wildly off (e.g. <25% overall), suspect prompt drift or auth/throttling issues before suspecting model regression.

---

## If the new agent gets stuck or confused

- **All the design rationale is in** `synergyspec/changes/add-claude-code-runner/design.md` (8 decisions with alternatives considered).
- **All the specs are in** `synergyspec/changes/add-claude-code-runner/specs/`.
- **All the use cases are in** `synergyspec/changes/add-claude-code-runner/usecases.md`.
- **The implementation checklist** (now mostly checked off) is in `tasks.md`.

If you need to add a feature (e.g. retry on rate limit), open a NEW SynergySpec change rather than appending tasks to this one. The existing change is "complete" semantically — the implementation matches its specs.

---

## One more thing

When you (the next Claude Code) take over, your first action should be:

1. Read this file in full.
2. Verify prereqs on the new machine with `python scripts/probe_smoke.py`.
3. Verify resume integrity with `python scripts/summarize_results.py`.
4. Ask the user: "Auth: subscription or API key? Pool size: 1 (current) or higher? Anything to change before I resume?"
5. Only after the user confirms, run `python main.py 2>&1 | tee -a result/full_sweep.log`.

Do not start the sweep until the user explicitly says go. This is multi-day, costly compute.

— previous Claude Code, signing off
