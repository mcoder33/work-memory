"""Include the Claude adapter checks in the repository's normal test command."""

import importlib.util
from pathlib import Path


def load_tests(loader, tests, pattern):
    source = Path(__file__).resolve().parents[1] / "integrations/claude/test_workmem_claude.py"
    spec = importlib.util.spec_from_file_location("workmem_claude_checks", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return loader.loadTestsFromModule(module)
