"""Offline regression tests for subscriber cron installation and recovery."""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ("setup_subscriber_crontab.sh", "setup_subscriber_docker_crontab.sh")
BASE = "# unrelated\n10 2 * * * echo keep\n"


@pytest.fixture
def sandbox(tmp_path):
    project = tmp_path / "project space ' $ %"
    project.mkdir()
    (project / "subscriber.py").touch()
    (project / "Dockerfile").touch()
    (project / ".env").touch()
    config = project / "trading/config/kis_devlp.yaml"
    config.parent.mkdir(parents=True)
    config.touch()
    home = tmp_path / "home"
    home.mkdir()
    binaries = tmp_path / "bin"
    binaries.mkdir()
    cron = tmp_path / "crontab"
    cron.write_text(BASE)
    def stub(name, body):
        path = binaries / name
        path.write_text("#!/bin/bash\nset -eu\n" + body)
        path.chmod(0o755)
    stub("crontab", '''case "${1:-}" in
-l) cat "$CRON_FILE" ;;
-r) : > "$CRON_FILE" ;;
*) cp "$1" "$CRON_FILE" ;;
esac
''')
    stub("timedatectl", 'printf "%s\\n" "${FAKE_TZ:-Asia/Seoul}"\n')
    stub("docker", "exit 0\n")
    env = dict(os.environ, HOME=str(home), PROJECT_DIR=str(project),
               PATH=f"{binaries}:{os.environ['PATH']}", CRON_FILE=str(cron),
               PYTHON_PATH=sys.executable, AUTO_SHUTDOWN="true",
               SHUTDOWN_COMMAND="printf '%s' 'a b%$'", AUTO_BUILD_IMAGE="false")
    def run(script, *args, extra=None, input=""):
        return subprocess.run(["/bin/bash", str(ROOT / script), *args], env={**env, **(extra or {})},
                              input=input, text=True, capture_output=True)
    return cron, env, run


def marker(script, side):
    docker = " DOCKER" if "docker" in script else ""
    return f"# {side} PRISM-INSIGHT SUBSCRIBER{docker} CRON"


def install_args(script):
    return ("--install-cron-only", "--non-interactive") if "docker" in script else ("--install", "--non-interactive")


def uninstall_args(script):
    return ("--uninstall-cron-only", "--non-interactive") if "docker" in script else ("--uninstall", "--non-interactive")


@pytest.mark.parametrize("script", SCRIPTS)
def test_install_reinstall_remove_and_reinstall(sandbox, script):
    cron, env, run = sandbox
    first = run(script, *install_args(script))
    assert first.returncode == 0, first.stdout + first.stderr
    installed = cron.read_text()
    assert installed.startswith(BASE)
    assert installed.count(marker(script, "BEGIN")) == 1
    assert installed.count(marker(script, "END")) == 1
    jobs = [line for line in installed.splitlines() if re.match(r"^\d+ \d+ \*", line)]
    assert len(jobs) == 7  # six managed jobs plus the unrelated job
    for schedule in ("0 9 * * 1-5", "31 15 * * 1-5", "30 22 * * 1-5", "30 23 * * 1-5", "1 5 * * 2-6", "1 6 * * 2-6"):
        assert sum(line.startswith(schedule + " ") for line in jobs) == 1
    # Ignore the generated timestamp when comparing consecutive installs.
    again = run(script, *install_args(script))
    assert again.returncode == 0, again.stdout + again.stderr
    assert re.sub(r"on .*", "on DATE", cron.read_text()) == re.sub(r"on .*", "on DATE", installed)
    removed = run(script, *uninstall_args(script))
    assert removed.returncode == 0, removed.stdout + removed.stderr
    assert cron.read_text() == BASE
    assert run(script, *install_args(script)).returncode == 0
    assert cron.read_text().count(marker(script, "BEGIN")) == 1


@pytest.mark.parametrize("script", SCRIPTS)
@pytest.mark.parametrize("bad", ["# BEGIN PRISM-INSIGHT SUBSCRIBER{docker} CRON\n", "# END PRISM-INSIGHT SUBSCRIBER{docker} CRON\n", "# BEGIN PRISM-INSIGHT SUBSCRIBER{docker} CRON\n# BEGIN PRISM-INSIGHT SUBSCRIBER{docker} CRON\n# END PRISM-INSIGHT SUBSCRIBER{docker} CRON\n"])
def test_broken_markers_are_never_overwritten(sandbox, script, bad):
    cron, _, run = sandbox
    original = BASE + bad.format(docker=" DOCKER" if "docker" in script else "")
    cron.write_text(original)
    for args in (install_args(script), uninstall_args(script)):
        assert run(script, *args).returncode != 0
        assert cron.read_text() == original


@pytest.mark.parametrize("script", SCRIPTS)
@pytest.mark.parametrize("field", ["SHUTDOWN_COMMAND", "LOG_DIR", "HOME"])
def test_newlines_are_rejected_without_crontab_change(sandbox, script, field):
    cron, _, run = sandbox
    result = run(script, *install_args(script), extra={field: "bad\n* * * * * injected"})
    assert result.returncode != 0, result.stdout + result.stderr
    assert cron.read_text() == BASE


@pytest.mark.parametrize("script", SCRIPTS)
def test_shell_values_survive_cron_and_shell_parsing(sandbox, script, tmp_path):
    cron, env, run = sandbox
    assert run(script, *install_args(script)).returncode == 0
    line = next(line for line in cron.read_text().splitlines() if line.startswith("0 9 * * 1-5 "))
    command = line.split(" ", 5)[5]
    # Cron consumes a backslash before each percent before passing the command to bash.
    command = command.replace(r"\%", "%")
    capture = tmp_path / "capture"
    fakebash = tmp_path / "bash"
    fakebash.write_text('#!/bin/sh\nprintf "%s\\n" "$PROJECT_DIR" "$SHUTDOWN_COMMAND" > "$CAPTURE"\n')
    fakebash.chmod(0o755)
    result = subprocess.run(["/bin/bash", "-c", command], env={**env, "PATH": f"{tmp_path}:{env['PATH']}", "CAPTURE": str(capture)}, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert capture.read_text().splitlines() == [env["PROJECT_DIR"], env["SHUTDOWN_COMMAND"]]


def test_installer_recovery_rejects_stale_marker(sandbox, tmp_path):
    cron, _, run = sandbox
    original = BASE + marker(SCRIPTS[1], "BEGIN") + "\n"
    cron.write_text(original)
    result = run("install_prism_docker.sh", "--uninstall-cron", "--non-interactive", "--install-dir", str(tmp_path / "missing"))
    assert result.returncode != 0, result.stdout + result.stderr
    assert cron.read_text() == original


@pytest.mark.parametrize("script", SCRIPTS)
def test_missing_crontab_fails(sandbox, script, tmp_path):
    cron, _, run = sandbox
    if "docker" in script:
        extra = {"CRONTAB_BIN": str(tmp_path / "missing")}
    else:
        # Hide crontab while retaining the basic utilities needed by the script.
        bins = tmp_path / "limited"
        bins.mkdir()
        for name in ("dirname", "basename", "mkdir", "date", "tr", "cat", "mktemp", "awk", "rm"):
            source = Path("/usr/bin") / name
            (bins / name).symlink_to(source)
        (bins / "timedatectl").symlink_to(tmp_path / "bin/timedatectl")
        extra = {"PATH": str(bins)}
    result = run(script, *install_args(script), extra=extra)
    assert result.returncode != 0
    assert cron.read_text() == BASE


def test_missing_python_does_not_block_cron_recovery(sandbox, tmp_path):
    cron, _, run = sandbox
    bins = tmp_path / "limited-python"
    bins.mkdir()
    for name in ("dirname", "basename", "mkdir", "date", "tr", "cat", "mktemp", "awk", "rm", "cp"):
        (bins / name).symlink_to(Path("/usr/bin") / name)
    for name in ("crontab", "timedatectl"):
        (bins / name).symlink_to(tmp_path / "bin" / name)
    extra = {"PATH": str(bins), "PYTHON_PATH": ""}
    assert run(SCRIPTS[0], *install_args(SCRIPTS[0]), extra=extra).returncode != 0
    assert cron.read_text() == BASE
    assert run(SCRIPTS[0], *uninstall_args(SCRIPTS[0]), extra=extra).returncode == 0
    assert cron.read_text() == BASE


@pytest.mark.parametrize("script", SCRIPTS)
def test_non_kst_is_refused_without_changing_crontab(sandbox, script):
    cron, _, run = sandbox
    result = run(script, *install_args(script), extra={"FAKE_TZ": "UTC"}, input="n\n")
    assert result.returncode != 0
    assert cron.read_text() == BASE


def test_installer_recovery_missing_crontab_fails(sandbox, tmp_path):
    cron, _, run = sandbox
    result = run("install_prism_docker.sh", "--uninstall-cron", "--non-interactive", "--install-dir", str(tmp_path / "missing"), extra={"CRONTAB_BIN": str(tmp_path / "absent")})
    assert result.returncode != 0
    assert cron.read_text() == BASE


@pytest.mark.parametrize("script", SCRIPTS)
@pytest.mark.parametrize("output", ["", "failure"])
def test_timezone_falls_back_when_timedatectl_has_no_result(sandbox, script, tmp_path, output):
    cron, env, run = sandbox
    binaries = tmp_path / "bin"
    timedatectl = binaries / "timedatectl"
    timedatectl.write_text("#!/bin/bash\n" + ("exit 1\n" if output == "failure" else "exit 0\n"))
    cat = binaries / "cat"
    cat.write_text('#!/bin/bash\nif [ "${1:-}" = /etc/timezone ]; then printf "Asia/Seoul\\n"; else exec /bin/cat "$@"; fi\n')
    cat.chmod(0o755)
    date = binaries / "date"
    date.write_text('#!/bin/bash\nif [ "${1:-}" = +%Z ]; then echo KST; else exec /bin/date "$@"; fi\n')
    date.chmod(0o755)
    result = run(script, *install_args(script))
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker(script, "BEGIN") in cron.read_text()
