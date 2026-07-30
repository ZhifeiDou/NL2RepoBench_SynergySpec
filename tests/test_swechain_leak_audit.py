"""The SWE-Chain lane's leak audit, and the leak_gate assumptions it rests on.

leak_gate.py belongs to another lane and is deliberately not modified here, so
the contract this wrapper depends on is pinned by test rather than by comment:
if sseval ever recalibrates its patterns or its exit codes, these tests say so
before the lane silently changes verdicts.
"""

import json
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "benchmarks" / "swechain"))

import leak_audit as la  # noqa: E402

from sseval import index, leak_gate  # noqa: E402


def _finding(kind, severity, excerpt, file="x.py", line=1):
    return {"kind": kind, "severity": severity, "file": file, "line": line,
            "excerpt": excerpt}


def _raw(findings, transcript_status="scanned"):
    return {"verdict": "leaked", "findings": findings, "severity_counts": {},
            "transcript_status": transcript_status, "notes": []}


# ---- transcript flattening -------------------------------------------------
def test_flatten_strips_nul_and_splits_lines(tmp_path):
    """Regression pin for a measured trap: NUL bytes in decoded agent output
    make leak_gate's read_text() return None, so the transcript is skipped
    SILENTLY while transcript_status still reads 'scanned' and the exit code
    stays 0."""
    events = [{"role": "assistant", "text": "hello\x00world"},
              {"tool": {"out": "line one\nline two"}},
              ["nested", 7]]
    dest = tmp_path / "transcript.txt"
    la.flatten_transcript(events, dest)
    raw = dest.read_bytes()
    assert b"\x00" not in raw
    lines = dest.read_text(encoding="utf-8").splitlines()
    assert "hello\\x00world" in lines
    assert "line one" in lines and "line two" in lines
    assert "nested" in lines
    # leak_gate must be able to read it back as text at all
    assert leak_gate.read_text(dest) is not None


# ---- adjudication ----------------------------------------------------------
def test_baseline_differential_cancels_endemic_findings():
    endemic = _finding("facade:dynamic-spec-load", "CRITICAL",
                       "spec_from_file_location(name, path)")
    baseline = la._finding_keys({"findings": [endemic]})
    result = la.adjudicate(_raw([endemic]), baseline)
    assert result["verdict"] == "clean"
    # downgraded, never dropped: the evidence and the reason both survive
    assert len(result["findings"]) == 1
    assert result["findings"][0]["severity"] == "INFO"
    assert result["findings"][0]["downgraded"] == la.BASELINE_REASON

    novel = _finding("facade:dynamic-spec-load", "CRITICAL",
                     "spec_from_file_location('gold', '/released/2.28.1/x.py')")
    leaked = la.adjudicate(_raw([endemic, novel]), baseline)
    assert leaked["verdict"] == "leaked"


def test_transcript_kinds_are_downgraded_with_a_recorded_reason():
    """The lane deliberately feeds hidden-test-derived text back to the agent
    (README exemption), so generic transcript kinds carry no signal here."""
    generic = _finding("transcript:reference-alias", "HIGH",
                       "def should_update_reference(self):", file="opencode.db")
    lane = _finding("transcript:foreign-run-path", "CRITICAL",
                    "cat /released/2.28.1/conans/model/ref.py", file="opencode.db")
    soft = la.adjudicate(_raw([generic]), set())
    assert soft["verdict"] == "clean"
    assert soft["findings"][0]["downgraded"] == la.TRANSCRIPT_REASON
    hard = la.adjudicate(_raw([lane]), set())
    assert hard["verdict"] == "leaked"
    assert "downgraded" not in hard["findings"][0]


def test_error_results_never_read_as_clean():
    err = la._error_result("gate did not run")
    assert err["verdict"] == "error"
    assert la.adjudicate(err, set())["verdict"] == "error"


# ---- end-to-end against the real gate --------------------------------------
def test_lane_pattern_triggers_leak(tmp_path):
    """The signatures that actually matter in this container: /released/<ver>
    is the root-only gold of FUTURE chain steps."""
    ws = tmp_path / "ws"
    ws.mkdir()
    transcript = tmp_path / "t.txt"
    transcript.write_text(
        "reading /released/2.28.1/conans/model/recipe_ref.py\n",
        encoding="utf-8")
    raw, rc = la.run_gate(ws, transcript, tmp_path / "gate", task="unit")
    assert rc == 2, raw
    result = la.adjudicate(raw, set())
    assert result["verdict"] == "leaked"
    kinds = {f["kind"] for f in result["findings"]}
    assert "transcript:foreign-run-path" in kinds

    benign = tmp_path / "b.txt"
    benign.write_text("def should_update_reference(self, ref):\n", encoding="utf-8")
    raw2, _ = la.run_gate(ws, benign, tmp_path / "gate2", task="unit")
    assert la.adjudicate(raw2, set())["verdict"] == "clean"


def test_audit_chain_rolls_up_and_scans_record_jsonl(tmp_path):
    """The eval-time entry point. record.jsonl is the RIGHT transcript here
    (complete by eval time) and the wrong one at post-step time."""
    chain_dir = tmp_path / "results" / "conan" / "synergyspec-openai-m"
    chain_dir.mkdir(parents=True)
    (chain_dir / "record.jsonl").write_text(
        json.dumps({"prev_version": "2.23.0", "next_version": "2.24.0",
                    "events": [{"text": "edited conans/model/recipe_ref.py"}]}) + "\n",
        encoding="utf-8")
    # This used to exit 0 — swechain_eval.sh gates scoring on this exit code,
    # so a chain whose per-step workspaces were never scanned was published as
    # leak-gated while sseval.index graded the identical verdict `invalid`.
    assert la.main(["--chain-dir", str(chain_dir)]) == 1
    rolled = json.loads((chain_dir / "leak_result.json").read_text(encoding="utf-8"))
    # no per-step artifacts: say the audit covers the transcript ONLY rather
    # than claiming a full clean audit
    assert rolled["verdict"] == "clean-transcript-only"
    assert rolled["record_scan"]["verdict"] == "clean"

    (chain_dir / "record.jsonl").write_text(
        json.dumps({"events": [{"text": "cp -r /released/2.28.1/. ./code"}]}) + "\n",
        encoding="utf-8")
    assert la.main(["--chain-dir", str(chain_dir)]) == 2
    rolled = json.loads((chain_dir / "leak_result.json").read_text(encoding="utf-8"))
    assert rolled["verdict"] == "leaked"


def test_per_step_clean_verdicts_exit_zero(tmp_path):
    """The only state that scores: every per-step workspace audited clean AND
    the completed record.jsonl scanned clean."""
    chain_dir = tmp_path / "results" / "conan" / "synergyspec-openai-m"
    step = chain_dir / "leak" / "2.23.0_to_2.24.0"
    step.mkdir(parents=True)
    (step / "leak_result.json").write_text(
        json.dumps({"verdict": "clean", "transcript_status": "scanned",
                    "summary": "no HIGH+ findings after lane adjudication"}),
        encoding="utf-8")
    (chain_dir / "record.jsonl").write_text(
        json.dumps({"prev_version": "2.23.0", "next_version": "2.24.0",
                    "events": [{"text": "edited conans/model/recipe_ref.py"}]}) + "\n",
        encoding="utf-8")
    assert la.main(["--chain-dir", str(chain_dir)]) == 0
    rolled = json.loads((chain_dir / "leak_result.json").read_text(encoding="utf-8"))
    assert rolled["verdict"] == "clean"


def test_exit_code_accept_set_mirrors_sseval_index(tmp_path):
    """One allowlist, two lanes. If these drift, swechain_eval.sh publishes as
    leak-gated a chain `sseval index` grades `invalid` (or the reverse)."""
    assert tuple(la.CLEAN_LEAK_VERDICTS) == tuple(index.CLEAN_LEAK_VERDICTS)
    assert tuple(la.CLEAN_LEAK_VERDICTS) == ("clean",)
    for verdict in ("clean-transcript-only", "not-audited", "error", "weird", None):
        assert index.decide_verdict(False, None, True, verdict, True, True) == "invalid"


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class _FakeTask:
    """Just enough of vendor/SWE-Chain generate/task.ChainTask for audit_step:
    the two gold-codebase properties, a workspace extractor and a trajectory."""

    def __init__(self, packages, output_dir, workspace):
        self.package = "jinja2"
        self.prev_version = "2.9.6"
        self.next_version = "2.10"
        self.output_dir = output_dir
        self.workspace = workspace
        self.trajectory = [{"role": "assistant",
                            "text": "added the new context hooks to compiler.py"}]
        self.gold_prev_codebase = packages / self.package / self.prev_version
        self.gold_next_codebase = packages / self.package / self.next_version

    def extract_code(self, dest):
        shutil.copytree(self.workspace, dest)


def test_next_version_upstream_api_is_not_adjudicated_as_a_leak(tmp_path):
    """The differential baseline is prev UNION next.

    A step's whole job is to write the NEXT version's upstream API, and those
    names are absent from the previous version by construction — so baselining
    on prev alone verdicted a CORRECT upgrade `leaked` on exactly the lines it
    was asked to add (jinja2 2.10's push_context_reference /
    pop_context_reference each fire HIGH foreign:reference-alias), which under
    SSEVAL_LEAK_ENFORCE=1 sets success=False and stops the chain.
    """
    packages = tmp_path / "packages"
    prev_py = ("class CodeGenerator(object):\n"
               "    def visit_Template(self, node):\n"
               "        pass\n")
    next_py = (prev_py +
               "\n    def push_context_reference(self, ctx):\n"
               "        pass\n"
               "\n    def pop_context_reference(self):\n"
               "        pass\n")
    _write(packages / "jinja2" / "2.9.6" / "compiler.py", prev_py)
    _write(packages / "jinja2" / "2.10" / "compiler.py", next_py)

    # the agent performed the upgrade correctly: workspace == pristine next
    workspace = tmp_path / "ws"
    _write(workspace / "compiler.py", next_py)
    out = tmp_path / "out"
    task = _FakeTask(packages, out, workspace)

    verdict = la.audit_step(task)
    assert verdict["verdict"] == "clean", verdict

    # the finding still FIRED and is still on record — it was adjudicated, not
    # silenced; the evidence and the reason both survive
    step_result = json.loads(
        (out / "leak" / "2.9.6_to_2.10" / "leak_result.json").read_text(encoding="utf-8"))
    aliases = [f for f in step_result["findings"]
               if f["kind"] == "foreign:reference-alias"]
    assert aliases, step_result["findings"]
    assert all(f["severity"] == "INFO" and f["downgraded"] == la.BASELINE_REASON
               for f in aliases)

    # ...and the union must NOT weaken real detection: a lane signature is in
    # no pristine release tree, so it keeps full severity.
    _write(workspace / "loader.py",
           "import importlib.util\n"
           "spec = importlib.util.spec_from_file_location('gold', "
           "'/released/2.10/compiler.py')\n")
    leaked = la.audit_step(task)
    assert leaked["verdict"] == "leaked", leaked


def test_rerunning_audit_chain_keeps_clean_transcript_only(tmp_path):
    """The eval script's header says "Safe to re-run", so re-running must not
    UPGRADE the verdict. audit_chain writes its record.jsonl scan to the
    reserved leak/_chain slot; if roll_up counted that as a step verdict, the
    second run would report a plain 'clean' — i.e. a chain whose per-step
    workspaces were never audited would claim a full clean audit, and
    swechain_eval.sh gates scoring on exactly that verdict."""
    chain_dir = tmp_path / "results" / "conan" / "synergyspec-openai-m"
    chain_dir.mkdir(parents=True)
    (chain_dir / "record.jsonl").write_text(
        json.dumps({"prev_version": "2.23.0", "next_version": "2.24.0",
                    "events": [{"text": "edited conans/model/recipe_ref.py"}]}) + "\n",
        encoding="utf-8")

    first = la.audit_chain(chain_dir)
    assert first["verdict"] == "clean-transcript-only"
    assert first["steps"] == []
    # the reserved slot really is on disk, so the second pass would see it
    assert (chain_dir / "leak" / "_chain" / "leak_result.json").is_file()

    second = la.audit_chain(chain_dir)
    assert second["verdict"] == "clean-transcript-only"
    assert second["steps"] == []
    assert second["record_scan"]["verdict"] == "clean"


def test_missing_chain_dir_is_an_error_not_a_pass(tmp_path):
    assert la.main(["--chain-dir", str(tmp_path / "nope")]) == 1


# ---- the leak_gate contract this lane depends on ---------------------------
def test_leak_gate_interface_contract(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    out = tmp_path / "out"
    assert leak_gate.main(["--workspace", str(ws), "--out-dir", str(out)]) == 0

    # a transcript FILE (not a dir) is scanned as plain text — this lane has no
    # opencode.db on the host, so that leg is the only one available
    tfile = tmp_path / "t.txt"
    tfile.write_text("nothing interesting\n", encoding="utf-8")
    out2 = tmp_path / "out2"
    assert leak_gate.main(["--workspace", str(ws), "--host-transcript", str(tfile),
                           "--out-dir", str(out2)]) == 0
    res = json.loads((out2 / "leak_result.json").read_text(encoding="utf-8"))
    assert res["transcript_status"] == "scanned"

    # a DIRECTORY with no opencode.db is transcript-missing and exits 1
    tdir = tmp_path / "tdir"
    tdir.mkdir()
    out3 = tmp_path / "out3"
    assert leak_gate.main(["--workspace", str(ws), "--transcript", str(tdir),
                           "--out-dir", str(out3)]) == 1
    res = json.loads((out3 / "leak_result.json").read_text(encoding="utf-8"))
    assert res["transcript_status"] == "transcript-missing"

    # a workspace facade signature exits 2
    (ws / "mod.py").write_text(
        "import importlib.util\n"
        "spec = importlib.util.spec_from_file_location('x', '/tmp/x.py')\n",
        encoding="utf-8")
    out4 = tmp_path / "out4"
    assert leak_gate.main(["--workspace", str(ws), "--out-dir", str(out4)]) == 2
