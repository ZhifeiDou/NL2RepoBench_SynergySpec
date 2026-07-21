# ============================================================================
# ss-smoke-builder — BUILD-side container for the SynergySpec NL2Repo smoke test
# ----------------------------------------------------------------------------
# Holds ONLY the agent toolchain (node + opencode + SynergySpec + python).
# It is launched with the canonical three bind mounts:
#   1. task workspace at /workspace (rw), containing only start.md;
#   2. staged opencode config at /home/builder/.config/opencode (ro);
#   3. _ocdata at /home/builder/.local/share/opencode (rw).
# This gives the build agent no path to the host drive, sibling version runs,
# the grader tests, or any reference solution.
# Grading happens later in a SEPARATE container built FROM the task's GHCR image
# (see ../openhands/post_processor.py create_dockerfile / run_test_commands).
#
# Build:
#   docker build -t ss-smoke-builder:<ssver> \
#       --build-arg SS_VERSION=<ssver> -f builder.Dockerfile .
# ============================================================================
FROM node:20-bookworm

# Version under test — bump SS_VERSION each time you smoke-test a new SynergySpec.
ARG SS_VERSION=2.1.2
ARG OPENCODE_VERSION=1.17.7

ENV SYNERGYSPEC_SELFEVOLVING_TELEMETRY=0

# Stable image path to the canonical self-evolution policy seed (built below).
# Host provisioning copies $SS_POLICY_SEED/self-evolution into a run's workspace
# under .synergyspec-selfevolving/ so loop-v2 episodes have a baseline/lineage.
ENV SS_POLICY_SEED=/opt/ss-policy-seed

# Python toolchain for the agent's own TDD loop (pip install -e ., pytest).
# NOTE: this is only to help the agent build; the authoritative grade is produced
# in the task's GHCR image, not here.
# Reproducibility: the base tag `node:20-bookworm` already pins the OS + node line,
# and `--no-install-recommends` keeps the package set minimal/deterministic. We
# intentionally do NOT hard-pin apt versions here: Debian bookworm point releases
# rotate package versions out of the archive, so a frozen version string would
# make the image FAIL to build over time. The GHCR grading image — not this
# builder — is the authoritative, version-locked environment.
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip python3-venv python3-dev build-essential git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Agent CLIs: opencode + the SynergySpec version under test (both public on npm).
RUN npm install -g opencode-ai@${OPENCODE_VERSION} synergyspec-selfevolving@${SS_VERSION}

# ----------------------------------------------------------------------------
# rec #6 — canonical self-evolution POLICY SEED at /opt/ss-policy-seed.
# ----------------------------------------------------------------------------
# Loop-v2 episodes need a baseline/lineage instead of starting from an empty
# policy. Host provisioning copies this seed into a run's workspace so the very
# first episode already has policy/ (ledger + v0 design-template snapshot) to
# diff against. We build it ONCE here so every run starts from the same baseline.
#
# How the seed is assembled (in a scratch dir, as root, then frozen under /opt):
#   1. `synergyspec-selfevolving init --tools opencode --force .` materialises a
#      project's `.synergyspec-selfevolving/` (this is the exact invocation
#      ss_build.sh uses, so the seed matches what the agent would produce).
#   2. `init` alone does NOT emit the self-evolution `policy/` snapshots — those
#      are only written by the first self-evolution change/episode. So we also
#      synthesise the canonical v0 baseline from the installed package's
#      authoritative template:
#        node -e "require.resolve('synergyspec-selfevolving/package.json')" gives
#        the package root; the canonical design template lives at
#        <pkg>/schemas/spec-driven/templates/design.md. We snapshot it as the
#        artifact-template:design v0 (manifest + files/ + a v0 'init' ledger
#        line whose sha256 is computed from the real file, so it stays valid).
# This mirrors the real on-disk layout under
#   .synergyspec-selfevolving/self-evolution/policy/
#       in-flight.json            -> {}
#       ledger.ndjson             -> one v0 'init' line for artifact-template:design
#       locks/                    -> empty (advisory lock dir)
#       snapshots/artifact-template-design/v0/{manifest.json,files/...}
#
# Build-time best effort: every step is guarded so a packaging change in a future
# SS_VERSION (e.g. a relocated template) degrades to a still-valid partial seed
# rather than failing the image build. See the TODO below for what host
# provisioning must top up if the package layout ever diverges from this.
RUN set -eu; \
    SEED=/opt/ss-policy-seed; \
    SE="$SEED/self-evolution"; \
    POLICY="$SE/policy"; \
    SNAP="$POLICY/snapshots/artifact-template-design/v0"; \
    REL="synergyspec-selfevolving/schemas/spec-driven/templates/design.md"; \
    mkdir -p "$POLICY/locks" "$SE/episodes" "$SNAP/files/synergyspec-selfevolving/schemas/spec-driven/templates"; \
    # (1) Throwaway `init` so the seed mirrors a real project init. Best-effort:
    #     if init changes shape in a future version we still synthesise policy/.
    ( SCRATCH="$(mktemp -d)"; cd "$SCRATCH" \
        && synergyspec-selfevolving init --tools opencode --force . >/dev/null 2>&1 || true; \
        if [ -d "$SCRATCH/.synergyspec-selfevolving/self-evolution" ]; then \
            cp -a "$SCRATCH/.synergyspec-selfevolving/self-evolution/." "$SE/" 2>/dev/null || true; \
        fi; \
        rm -rf "$SCRATCH" ); \
    # (2) Locate the installed package root and the canonical design template.
    PKG_JSON="$(node -e "process.stdout.write(require.resolve('synergyspec-selfevolving/package.json'))" 2>/dev/null || true)"; \
    PKG_DIR="$(dirname "$PKG_JSON" 2>/dev/null || true)"; \
    SRC_TMPL=""; \
    if [ -n "$PKG_DIR" ] && [ -f "$PKG_DIR/schemas/spec-driven/templates/design.md" ]; then \
        SRC_TMPL="$PKG_DIR/schemas/spec-driven/templates/design.md"; \
    else \
        # Fallback: scan the global node_modules for the canonical template path.
        SRC_TMPL="$(find "$(npm root -g)" -path '*/schemas/spec-driven/templates/design.md' 2>/dev/null | head -n1 || true)"; \
    fi; \
    # (3) Build the v0 design-template snapshot + ledger line iff we found the template.
    if [ -n "$SRC_TMPL" ] && [ -f "$SRC_TMPL" ]; then \
        cp "$SRC_TMPL" "$SNAP/files/$REL"; \
        SHA="$(sha256sum "$SRC_TMPL" | cut -d' ' -f1)"; \
        AT="$(date -u +%Y-%m-%dT%H:%M:%S.000Z)"; \
        printf '{\n  "version": 0,\n  "targetId": "artifact-template:design",\n  "at": "%s",\n  "files": [\n    {\n      "relPath": "%s",\n      "sha256": "%s"\n    }\n  ]\n}\n' \
            "$AT" "$REL" "$SHA" > "$SNAP/manifest.json"; \
        printf '{"schemaVersion":1,"version":0,"targetId":"artifact-template:design","at":"%s","action":"init","episodeId":null,"files":[{"relPath":"%s","sha256":"%s"}]}\n' \
            "$AT" "$REL" "$SHA" > "$POLICY/ledger.ndjson"; \
    else \
        # TODO(host-provisioning): the canonical design template was not found in
        # this image (package layout changed). The seed below has an empty
        # ledger and no v0 snapshot files. Host provisioning MUST copy the
        # installed package's self-evolution policy templates — specifically
        #   <synergyspec-selfevolving pkg>/schemas/spec-driven/templates/design.md
        # into
        #   $SNAP/files/$REL
        # and append a matching v0 'init' ledger line (sha256 of that file) to
        # $POLICY/ledger.ndjson so loop-v2 episodes get a real baseline/lineage.
        : > "$POLICY/ledger.ndjson"; \
        echo "WARN: ss-policy-seed built WITHOUT v0 design snapshot (template not found); see TODO" >&2; \
    fi; \
    # (4) Canonical empty in-flight map (no episode in flight in a fresh seed).
    [ -f "$POLICY/in-flight.json" ] || printf '{}\n' > "$POLICY/in-flight.json"; \
    # Record what landed in the seed for provenance / debugging.
    { echo "seed_root=$SEED"; echo "template_src=${SRC_TMPL:-<none>}"; \
      echo "has_v0_snapshot=$( [ -f "$SNAP/manifest.json" ] && echo yes || echo no )"; } \
      > "$SEED/seed-info.txt"

# Record what was baked in, for provenance.
RUN { echo "opencode=$(opencode --version 2>/dev/null || echo '?')"; \
      echo "synergyspec-selfevolving=$(synergyspec-selfevolving --version 2>/dev/null || echo '?')"; \
      echo "python=$(python3 --version 2>&1)"; \
      echo "node=$(node --version)"; \
      echo "ss_policy_seed=${SS_POLICY_SEED}"; } > /opt/ss-smoke-versions.txt

# Non-root so files written into the mounted workspace are not root-owned on the host.
RUN useradd -m -s /bin/bash builder
USER builder

# Pre-create the XDG dirs as builder, so bind-mounting a host dir onto
# ~/.local/share/opencode does NOT leave ~/.local root-owned (which would block
# opencode from creating ~/.local/state at startup -> EACCES, server exits).
RUN mkdir -p /home/builder/.local/share/opencode /home/builder/.local/state \
             /home/builder/.config /home/builder/.cache

RUN mkdir -p /home/builder/.config/opencode \
    && printf '*\n!.gitignore\n!opencode.json\n' > /home/builder/.config/opencode/.gitignore

WORKDIR /workspace

# opencode web UI / server port. Doc only — `docker run -p 4096:4096` is what publishes it.
EXPOSE 4096

# Default CMD is a shell (terminal fallback). The /smoke flow overrides this with
# `opencode serve --hostname 0.0.0.0 --port 4096` so you build + watch live in the browser.
CMD ["bash"]
