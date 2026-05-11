"""Prompt templates for the Claude Code runner.

One function per arm. Keeping these out of orchestration code makes A/B
prompt iteration cheap.
"""


def baseline_prompt(start_md_filename: str) -> str:
    """Single-shot implementation prompt, equivalent in intent to today's OpenHands prompt."""
    return (
        f"Read the file `{start_md_filename}` in the current directory. It specifies "
        f"a Python project to implement from scratch.\n\n"
        f"Implement the entire project as per the requirements specified in the document, "
        f"ensuring that the final product can be directly installed and tested in the "
        f"current directory (`pip install -e .` followed by the test commands described "
        f"in the document must succeed).\n\n"
        f"The running requirements MUST comply with the <API Usage Guide> section of the "
        f"document.\n\n"
        f"Place all implementation source files at the workspace root or under `src/` "
        f"following the project directory structure described in the document. Do not "
        f"introduce extra wrapper directories.\n\n"
        f"Work step by step until the project is fully implemented."
    )


def synergyspec_prompt(start_md_filename: str) -> str:
    """SynergySpec spec-driven prompt: run /synspec:propose then /synspec:apply.

    Explicitly anchors implementation files at the workspace root so the agent
    doesn't drop source code inside `synergyspec/changes/`.
    """
    return (
        f"Read the file `{start_md_filename}` in the current directory. It specifies "
        f"a Python project to implement from scratch.\n\n"
        f"Use the SynergySpec spec-driven workflow to deliver the project:\n"
        f"1. Run `/synspec:propose` with a kebab-case change name (e.g. "
        f"`implement-<project>`) and use the contents of `{start_md_filename}` as the "
        f"source description. This will produce proposal.md, usecases.md, specs, "
        f"design.md, and tasks.md under `synergyspec/changes/<name>/`.\n"
        f"2. Run `/synspec:apply` to implement every task.\n\n"
        f"CRITICAL CONSTRAINTS:\n"
        f"- The implementation source files (the actual Python package) MUST live at "
        f"the workspace root and/or under `src/` exactly as described in "
        f"`{start_md_filename}`'s \"Project Directory Structure\" section. "
        f"DO NOT place implementation code inside `synergyspec/changes/`. Only "
        f"SynergySpec artifacts (proposal/usecases/specs/design/tasks) belong there.\n"
        f"- The final repository MUST be installable via `pip install -e .` from the "
        f"workspace root and the test commands described in the document MUST pass.\n"
        f"- Comply strictly with the <API Usage Guide> section in `{start_md_filename}`.\n"
        f"- Work step by step until every task is complete; do not stop early."
    )
