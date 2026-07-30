# ============================================================================
# ss-smoke-builder — BUILD-side container for the SynergySpec NL2Repo smoke test
# ----------------------------------------------------------------------------
# Holds ONLY the agent toolchain (node + opencode + SynergySpec + python).
# A build cell is launched with the canonical three ordinary bind mounts:
#   1. task workspace at /workspace (rw), containing only start.md;
#   2. staged opencode config at /home/builder/.config/opencode (ro);
#   3. _ocdata at /home/builder/.local/share/opencode (rw).
# An explicit auth file adds one ro credential mount. The separate post-score
# learn-only invocation adds one more ro mount: harness objective.json directly
# over the canonical workspace golden-evidence path.
# This gives the build agent no path to the host drive, sibling version runs,
# the grader tests, or any reference solution.
# Grading happens later in a SEPARATE container built FROM the task's GHCR image
# (see ../openhands/post_processor.py create_dockerfile / run_test_commands).
#
# Build:
#   docker build -t ss-smoke-builder:<ssver> \
#       --build-arg SS_VERSION=<ssver> -f builder.Dockerfile .
# ============================================================================
# Multi-platform index digest for the Docker Official Image `node:20-bookworm`
# (resolved 2026-07-30). Keep the readable tag and immutable digest together.
# Refresh deliberately by querying:
#   https://hub.docker.com/v2/namespaces/library/repositories/node/tags/20-bookworm
# then review the upstream Node/Debian change, replace this digest, rebuild,
# and rerun tests/test_docker_and_ci.py.
FROM node:20-bookworm@sha256:8f693eaa7e0a8e71560c9a82b55fd54c2ae920a2ba5d2cde28bac7d1c01c9ba5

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
# Reproducibility: the base digest pins the starting OS + Node filesystem,
# and `--no-install-recommends` keeps the package set minimal/deterministic. We
# intentionally do NOT hard-pin apt versions here: Debian bookworm point releases
# rotate package versions out of the archive, so a frozen version string would
# make the image FAIL to build over time. The GHCR grading image — not this
# builder — is the authoritative, version-locked environment.
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip python3-venv python3-dev build-essential git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Agent CLIs: opencode + the SynergySpec version under test. Default source is
# the public npm registry; when an UNPUBLISHED dev build is under test, drop its
# `npm pack` tarball into docker/pkg/ (the packs are gitignored; the directory,
# checksum manifest, and placeholder are tracked) and it is installed instead.
# The tarball's sha256 is recorded in docker/pkg/SHA256SUMS for provenance, and
# /opt/ss-smoke-versions.txt below records what actually landed in the image.
#
# THE TARBALL IS ADDRESSED BY EXACT PATH, NEVER BY GLOB. `SS_VERSION` is the
# campaign's independent variable: it becomes the image tag, ss_build_result's
# "ss_version" and results.jsonl's "version". A glob installs whatever happens
# to be staged, so `ss-smoke-builder:3.0.2` could quietly contain a 3.0.3-dev
# pack with no artifact anywhere contradicting it. The rules, in order:
#   * nothing staged                 -> registry install of @${SS_VERSION};
#   * exactly the matching tarball   -> install that one file;
#   * several staged, or a staged
#     tarball for another version    -> FAIL the build.
# A non-matching staged pack is an ERROR rather than a silent registry
# fallback: staging a tarball is a deliberate "test THIS pack" instruction, and
# ignoring it is exactly how a mislabeled image gets made. /opt/ss-install-source.txt
# records which branch ran, for provenance.
COPY pkg/ /tmp/sspkg/
RUN set -eu; \
    want="/tmp/sspkg/synergyspec-selfevolving-${SS_VERSION}.tgz"; \
    staged="$(ls /tmp/sspkg/synergyspec-selfevolving-*.tgz 2>/dev/null || true)"; \
    n="$(printf '%s\n' "$staged" | grep -c . || true)"; \
    if [ "$n" -gt 1 ]; then \
        echo "ERROR: $n SynergySpec tarballs staged in docker/pkg/; stage exactly the one under test:" >&2; \
        printf '%s\n' "$staged" >&2; \
        exit 1; \
    fi; \
    if [ "$n" -eq 0 ]; then \
        echo "installing SynergySpec from the npm registry: synergyspec-selfevolving@${SS_VERSION}"; \
        npm install -g opencode-ai@${OPENCODE_VERSION} synergyspec-selfevolving@${SS_VERSION}; \
        echo "source=registry spec=synergyspec-selfevolving@${SS_VERSION}" > /opt/ss-install-source.txt; \
    else \
        if [ "$staged" != "$want" ]; then \
            echo "ERROR: staged tarball does not match SS_VERSION=${SS_VERSION}" >&2; \
            echo "       staged:   $staged" >&2; \
            echo "       expected: $want" >&2; \
            exit 1; \
        fi; \
        base="$(basename "$want")"; \
        if [ ! -f /tmp/sspkg/SHA256SUMS ]; then \
            echo "ERROR: local SynergySpec tarball requires docker/pkg/SHA256SUMS" >&2; \
            exit 1; \
        fi; \
        expected="$(awk -v f="$base" '{ p=$2; sub(/^\*/,"",p); if (p==f) print $1 }' /tmp/sspkg/SHA256SUMS | head -n1)"; \
        if [ -z "$expected" ]; then \
            echo "ERROR: docker/pkg/SHA256SUMS records no sha256 for $base" >&2; \
            exit 1; \
        fi; \
        actual="$(sha256sum "$want" | cut -d' ' -f1)"; \
        if [ "$expected" != "$actual" ]; then \
            echo "ERROR: sha256 mismatch for $base: SHA256SUMS=$expected actual=$actual" >&2; \
            exit 1; \
        fi; \
        echo "sha256 verified for $base: $actual"; \
        echo "installing SynergySpec from local tarball: $want"; \
        npm install -g opencode-ai@${OPENCODE_VERSION} "$want"; \
        echo "source=tarball file=$base sha256=$actual" > /opt/ss-install-source.txt; \
    fi

# Refuse to produce a MISLABELED image. Everything downstream (image tag,
# ss_build_result.json, results.jsonl "version") reports ${SS_VERSION} on the
# strength of this build arg alone, so the package that actually landed must BE
# that version. Only semver build metadata (+...) is ignored; a dist-tag such as
# `latest` is deliberately rejected — a provenance-critical image must be pinned.
RUN set -eu; \
    pkg="$(npm root -g)/synergyspec-selfevolving/package.json"; \
    [ -f "$pkg" ] || { echo "ERROR: synergyspec-selfevolving not installed at $pkg" >&2; exit 1; }; \
    installed="$(node -p "require('$pkg').version")"; \
    if [ "${installed%%+*}" != "${SS_VERSION%%+*}" ]; then \
        echo "ERROR: image would be mislabeled: SS_VERSION=${SS_VERSION} but installed synergyspec-selfevolving=${installed}" >&2; \
        exit 1; \
    fi; \
    echo "installed synergyspec-selfevolving=${installed} matches SS_VERSION=${SS_VERSION}"

# ----------------------------------------------------------------------------
# rec #6 — canonical self-evolution POLICY SEED at /opt/ss-policy-seed.
# ----------------------------------------------------------------------------
# Loop-v2 episodes need a baseline/lineage instead of starting from an empty
# policy. Host provisioning copies this seed into a run's workspace so the very
# first episode already has policy/ (ledger + v0 design-template snapshot) to
# diff against. We build it ONCE here so every run starts from the same baseline.
#
# How the seed is assembled (as root, then frozen under /opt):
#   1. Locate the installed package's authoritative design template:
#        `npm root -g` gives the global package root; the canonical template is
#        <pkg>/schemas/spec-driven/templates/design.md.
#   2. Snapshot it as artifact-template:design v0 (manifest + files/ + a v0
#      `init` ledger line whose sha256 is computed from the real file).
#
# We deliberately do not copy the output of a live `init` into the seed:
# generated timestamps and package-version-dependent extra state made the
# supposedly canonical seed nondeterministic. Runtime provisioning still runs
# project init; this image contributes only the deterministic learning state.
# This mirrors the real on-disk layout under
#   .synergyspec-selfevolving/self-evolution/policy/
#       in-flight.json            -> {}
#       ledger.ndjson             -> one v0 'init' line for artifact-template:design
#       locks/                    -> empty (advisory lock dir)
#       snapshots/artifact-template-design/v0/{manifest.json,files/...}
#
# Fail closed: a missing template, malformed manifest, empty ledger, or hash
# mismatch aborts the image build. A partial seed is not a baseline/lineage and
# must never be labeled as one.
RUN set -eu; \
    SEED=/opt/ss-policy-seed; \
    SE="$SEED/self-evolution"; \
    POLICY="$SE/policy"; \
    SNAP="$POLICY/snapshots/artifact-template-design/v0"; \
    REL="synergyspec-selfevolving/schemas/spec-driven/templates/design.md"; \
    mkdir -p "$POLICY/locks" "$SE/episodes" "$SNAP/files/synergyspec-selfevolving/schemas/spec-driven/templates"; \
    PKG_DIR="$(npm root -g)/synergyspec-selfevolving"; \
    [ -f "$PKG_DIR/package.json" ] || { echo "ERROR: installed SynergySpec package missing at $PKG_DIR" >&2; exit 1; }; \
    SRC_TMPL="$PKG_DIR/schemas/spec-driven/templates/design.md"; \
    [ -f "$SRC_TMPL" ] || { echo "ERROR: canonical policy template missing: $SRC_TMPL" >&2; exit 1; }; \
    cp "$SRC_TMPL" "$SNAP/files/$REL"; \
    SHA="$(sha256sum "$SRC_TMPL" | cut -d' ' -f1)"; \
    AT="1970-01-01T00:00:00.000Z"; \
    printf '{\n  "version": 0,\n  "targetId": "artifact-template:design",\n  "at": "%s",\n  "files": [\n    {\n      "relPath": "%s",\n      "sha256": "%s"\n    }\n  ]\n}\n' \
        "$AT" "$REL" "$SHA" > "$SNAP/manifest.json"; \
    printf '{"schemaVersion":1,"version":0,"targetId":"artifact-template:design","at":"%s","action":"init","episodeId":null,"files":[{"relPath":"%s","sha256":"%s"}]}\n' \
        "$AT" "$REL" "$SHA" > "$POLICY/ledger.ndjson"; \
    printf '{}\n' > "$POLICY/in-flight.json"; \
    # Validate the seed we label canonical, including the recorded file hash.
    node -e "JSON.parse(require('fs').readFileSync(process.argv[1], 'utf8'))" "$SNAP/manifest.json"; \
    node -e "JSON.parse(require('fs').readFileSync(process.argv[1], 'utf8'))" "$POLICY/in-flight.json"; \
    [ -s "$POLICY/ledger.ndjson" ] || { echo "ERROR: policy ledger is empty" >&2; exit 1; }; \
    [ "$(sha256sum "$SNAP/files/$REL" | cut -d' ' -f1)" = "$SHA" ] \
        || { echo "ERROR: policy snapshot hash mismatch" >&2; exit 1; }; \
    # Record what landed in the seed for provenance / debugging.
    { echo "seed_root=$SEED"; echo "template_src=$SRC_TMPL"; \
      echo "seed_timestamp=$AT"; echo "has_v0_snapshot=yes"; } \
      > "$SEED/seed-info.txt"

# Record what was baked in, for provenance. ss_version_requested is the build
# arg the image is TAGGED with; the RUN above already proved it equals the
# installed package version, so the two lines cannot disagree.
RUN { echo "opencode=$(opencode --version 2>/dev/null || echo '?')"; \
      echo "synergyspec-selfevolving=$(synergyspec-selfevolving --version 2>/dev/null || echo '?')"; \
      echo "ss_version_requested=${SS_VERSION}"; \
      cat /opt/ss-install-source.txt; \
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
