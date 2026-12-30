import os
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "run.sh"
READY = "READY: consume permission confirmed for projects/test/subscriptions/signals"
DENIED = "NOT READY: missing pubsub.subscriptions.consume on projects/test/subscriptions/signals"
WARNING_START = "=== WARNING: Pub/Sub subscription readiness failed ==="
WARNING_END = "=== END PUB/SUB READINESS WARNING ==="


@pytest.fixture
def launcher(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for command, body in {
        "git": "exit 0",
        "pip": "exit 0",
        "python": 'exec "$TEST_PYTHON" "$@"',
    }.items():
        binary = bin_dir / command
        binary.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        binary.chmod(0o755)

    (tmp_path / "check_pubsub_readiness.py").write_text(
        f"""import os
import signal
import sys
import time
from pathlib import Path

with Path("check-calls").open("a", encoding="utf-8") as calls:
    calls.write(sys.executable + "\\n")
mode = os.environ["TEST_READINESS"]
if mode == "hang":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Path("check-pid").write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(60)
if mode == "denied":
    print({DENIED!r}, file=sys.stderr)
    print("- supplemental metadata probe unavailable (permission denied)", file=sys.stderr)
    sys.exit(2)
assert os.environ["GCP_PROJECT_ID"] == "test"
assert os.environ["GCP_PUBSUB_SUBSCRIPTION_ID"] == "signals"
assert os.environ["GCP_CREDENTIALS_PATH"] == "stub.json"
print({READY!r})
print("- supplemental metadata probe unavailable (permission denied)")
""",
        encoding="utf-8",
    )
    (tmp_path / "subscriber.py").write_text(
        """import os
import sys
from pathlib import Path

Path("runtime-interpreter").write_text(sys.executable, encoding="utf-8")
print("stub runtime started")
sys.exit(int(os.environ["TEST_RUNTIME_EXIT"]))
""",
        encoding="utf-8",
    )
    settings = (
        "GCP_PROJECT_ID=test\n"
        "GCP_PUBSUB_SUBSCRIPTION_ID=signals\n"
        "GCP_CREDENTIALS_PATH=stub.json\n"
    )

    def run(mode="ready", *, dotenv="", exported=None, runtime_exit=0):
        (tmp_path / ".env").write_text(settings + dotenv, encoding="utf-8")
        env = os.environ.copy()
        for key in (
            "GCP_PROJECT_ID",
            "GCP_PUBSUB_SUBSCRIPTION_ID",
            "GCP_CREDENTIALS_PATH",
            "PRISM_STRICT_READINESS",
            "PRISM_READINESS_TIMEOUT_SECONDS",
            "PYTHON_DOTENV_DISABLED",
        ):
            env.pop(key, None)
        env.update(
            PATH=str(bin_dir) + os.pathsep + env["PATH"],
            TEST_PYTHON=sys.executable,
            TEST_READINESS=mode,
            TEST_RUNTIME_EXIT=str(runtime_exit),
        )
        env.update(exported or {})
        result = subprocess.run(
            ["bash", str(SCRIPT)],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert (tmp_path / "check-calls").read_text(encoding="utf-8").splitlines() == [sys.executable]
        return result

    return run


def test_ready_starts_runtime_with_one_ready_line(launcher, tmp_path):
    result = launcher()
    assert result.returncode == 0
    assert result.stdout.splitlines() == [READY, "stub runtime started"]
    assert result.stderr == ""
    assert (tmp_path / "runtime-interpreter").read_text(encoding="utf-8") == sys.executable


def test_not_ready_warns_and_starts_runtime(launcher):
    result = launcher("denied")
    assert result.returncode == 0
    assert result.stdout.splitlines() == ["stub runtime started"]
    lines = result.stderr.splitlines()
    assert lines.count(WARNING_START) == lines.count(WARNING_END) == 1
    assert lines[0] == WARNING_START
    assert lines[-1] == WARNING_END
    assert DENIED in lines
    assert "- supplemental metadata probe unavailable (permission denied)" in lines
    assert "roles/pubsub.subscriber" in result.stderr
    assert "GCP_CREDENTIALS_PATH" in result.stderr
    assert "project/subscription" in result.stderr


def test_strict_mode_stops_before_starting_runtime(launcher, tmp_path):
    result = launcher("denied", dotenv="PRISM_STRICT_READINESS=1\n")
    assert result.returncode != 0
    assert WARNING_START in result.stderr
    assert "runtime startup cancelled" in result.stderr
    assert not (tmp_path / "runtime-interpreter").exists()


def test_timeout_kills_check_and_starts_runtime(launcher, tmp_path):
    result = launcher(
        "hang",
        dotenv="PRISM_READINESS_TIMEOUT_SECONDS=20\n",
        exported={"PRISM_READINESS_TIMEOUT_SECONDS": "1"},
    )
    assert result.returncode == 0
    assert "stub runtime started" in result.stdout
    assert WARNING_START in result.stderr
    assert "timed out after 1s" in result.stderr
    assert WARNING_END in result.stderr
    check_pid = int((tmp_path / "check-pid").read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(check_pid, 0)


@pytest.mark.parametrize("mode", ["ready", "denied"])
def test_runtime_exit_code_passes_through(launcher, mode):
    result = launcher(mode, runtime_exit=37)
    assert result.returncode == 37
    assert "stub runtime started" in result.stdout


def test_bash_syntax():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)
