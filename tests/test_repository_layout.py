"""Repository organization contracts for local experiment artifacts."""

from pathlib import Path


REPO = Path(__file__).resolve().parents[1]


def _read(relative):
    return (REPO / relative).read_text(encoding="utf-8")


def test_layout_guides_are_present():
    assert (REPO / "docs" / "REPOSITORY-LAYOUT.md").is_file()
    assert (REPO / "runs" / "README.md").is_file()
    assert (REPO / "archive" / "README.md").is_file()


def test_swechain_launchers_group_logs_and_control_records():
    expected = {
        "scripts/swechain_launch.sh": (
            "logs/swechain/baseline",
            "control/swechain/baseline",
        ),
        "scripts/swechain_launch_selfevo.sh": (
            "logs/swechain/selfevo",
            "control/swechain/selfevo",
        ),
        "scripts/swechain_eval.sh": ("logs/swechain/evaluation",),
        "scripts/swechain_conan_after_pytest.sh": (
            "logs/swechain/selfevo",
            "control/swechain/selfevo",
        ),
    }
    for path, fragments in expected.items():
        text = _read(path)
        assert "_artifacts" in text, path
        for fragment in fragments:
            assert fragment in text, f"{path} does not route through {fragment}"


def test_nl2repo_and_hgm_helpers_group_auxiliary_outputs():
    detached = _read("scripts/nl2repo_run_detached.cmd")
    campaign = _read("scripts/selfevo_campaign.cmd")
    hgm = _read("scripts/hgm_exercise.sh")

    assert r"runs\_artifacts\logs\nl2repo" in detached
    assert r"runs\_artifacts\logs\nl2repo" in campaign
    assert "$ARTIFACTS/logs/hgm/" in hgm
    assert "$ARTIFACTS/scratch/hgm/" in hgm
