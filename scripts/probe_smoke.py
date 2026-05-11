"""One-off probe to validate imports and CLI discovery from inside WSL venv."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from runner_dispatcher import start_batch, _build_descriptors  # noqa: F401,E402
from claude_code.claude_app import probe_claude_cli, probe_synergyspec_cli  # noqa: E402

ok1, info1 = probe_claude_cli()
print(f"claude probe: ok={ok1} info={info1}")
ok2, info2 = probe_synergyspec_cli()
print(f"synergyspec probe: ok={ok2} info={info2}")
