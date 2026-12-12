"""Run the isolated candidate's Node regression suites under offline pytest.

On Linux Actions, missing Node or Git is a failure, not a silent skip.
The checkpoint tests use disposable local repositories, not network services.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SUITES = ROOT / ".automation" / "prism-v9-candidate" / "tests"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux offline runner and POSIX Git fixtures")
@pytest.mark.parametrize("suite", ["replay.test.mjs", "checkpoint-tree.test.mjs"])
def test_candidate_node_regression(suite):
    node = shutil.which("node")
    git = shutil.which("git")
    if not node or not git:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            pytest.fail("Node and Git are required for candidate regression tests in Linux CI")
        pytest.skip("Install Node.js and Git to run the candidate regression suites")
    path = SUITES / suite
    assert path.is_file(), f"Missing regression suite: {path}"
    result = subprocess.run(
        [node, "--test", "--test-reporter=tap", str(path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
