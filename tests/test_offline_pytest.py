import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


@pytest.mark.skipif(sys.platform != "linux", reason="The offline runner uses Linux seccomp")
def test_offline_runner_fails_socket_attempts_in_individual_tests(tmp_path):
    tests = Path(__file__).resolve().parent
    shutil.copyfile(tests / "conftest.py", tmp_path / "conftest.py")
    probe = tmp_path / "test_offline_probe.py"
    probe.write_text(
        textwrap.dedent(
            """\
            import asyncio
            import socket
            from _socket import getaddrinfo, socketpair
            from concurrent.futures import ThreadPoolExecutor

            def test_inet_socket():
                with socket.socket():
                    pass

            def test_unix_socket():
                with socket.socket(socket.AF_UNIX):
                    pass

            def test_unix_socketpair():
                for endpoint in socket.socketpair():
                    endpoint.close()

            def test_native_socketpair_alias():
                for endpoint in socketpair():
                    endpoint.close()

            def test_resolution_in_worker():
                with ThreadPoolExecutor() as pool:
                    pool.submit(getaddrinfo, "localhost", 80)

            def test_asyncio_self_pipe():
                asyncio.run(asyncio.sleep(0))
            """
        ),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env.pop("PRISM_TESTS_OFFLINE", None)  # The child runner must enable the fixture.
    result = subprocess.run(
        [
            sys.executable,
            str(tests.parent / "scripts" / "run_offline_pytest.py"),
            "-q",
            "--color=no",
            "--confcutdir",
            str(tmp_path),
            str(probe),
        ],
        cwd=tests.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    output = result.stdout + result.stderr
    assert result.returncode == pytest.ExitCode.TESTS_FAILED, output
    assert "5 failed, 1 passed" in output, output
    for name in (
        "inet_socket",
        "unix_socket",
        "unix_socketpair",
        "native_socketpair_alias",
        "resolution_in_worker",
    ):
        assert f"::test_{name}" in output, output
    for operation in ("socket creation", "socketpair creation", "socket.getaddrinfo"):
        assert f"PRISM_TESTS_OFFLINE=1 blocked {operation}" in output, output
