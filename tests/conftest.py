import _socket
import os
import socket
import sys
import tempfile
import textwrap
from contextvars import ContextVar
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

_TEST_CONFIG_DIR = tempfile.TemporaryDirectory(prefix="prism-insight-light-tests-")
CONFIG_FILE = Path(_TEST_CONFIG_DIR.name) / "kis_devlp.yaml"
os.environ["PRISM_KIS_CONFIG_PATH"] = str(CONFIG_FILE)
# Imports during collection can initialize token storage before any fixture.
os.environ["PRISM_RUNTIME_DIR"] = str(CONFIG_FILE.parent / "bootstrap_runtime")
# The receiver-side fresh-quote check would try real KIS authentication in
# legacy dispatch tests that exercise broker paths.  It stays disabled here;
# test_signal_safety.py exercises the enabled path with injected providers.
os.environ.setdefault("SIGNAL_FRESH_QUOTE_ENABLED", "false")
CONFIG_FILE.write_text(
    textwrap.dedent(
            """
            my_agent: test-agent
            default_mode: demo
            auto_trading: true
            default_product_code: "01"
            default_unit_amount: 100000
            default_unit_amount_usd: 250
            my_app: PSREALKEY
            my_sec: real-secret
            paper_app: PSVTTESTKEY
            paper_sec: paper-secret
            my_htsid: test-user
            prod: https://example.com
            vps: https://example.com
            ops: wss://example.com
            vops: wss://example.com
            accounts:
              - name: bootstrap-demo-kr
                mode: demo
                account: "12345678"
                product: "01"
                market: kr
                primary: true
              - name: bootstrap-demo-us
                mode: demo
                account: "87654321"
                product: "01"
                market: us
                primary: true
            """
    ).strip()
    + "\n",
    encoding="utf-8",
)


_OFFLINE_TESTS = os.environ.get("PRISM_TESTS_OFFLINE") == "1"
_RESOLUTION_EVENTS = {
    "socket.getaddrinfo",
    "socket.gethostbyaddr",
    "socket.gethostbyname",  # Also used by gethostbyname_ex.
    "socket.getnameinfo",
}
_UNIX_STREAM = (getattr(socket, "AF_UNIX", None), socket.SOCK_STREAM, 0)
_in_asyncio_self_pipe = ContextVar("in_asyncio_self_pipe", default=False)
_in_unix_socketpair = ContextVar("in_unix_socketpair", default=False)
_socket_violations = pytest.StashKey[list[str]]()
_active_socket_violations: list[str] | None = None


def _deny_socket_operation(operation, detail):
    violations = _active_socket_violations
    if violations is not None:
        message = (
            f"PRISM_TESTS_OFFLINE=1 blocked {operation} {detail!r}. "
            "Mock the network dependency in this test."
        )
        violations.append(message)
        pytest.fail(message, pytrace=False)


def _audit_socket_operation(event, args):
    if _active_socket_violations is None:
        return
    if event == "socket.__new__":
        if args[1:] == _UNIX_STREAM and (_in_asyncio_self_pipe.get() or _in_unix_socketpair.get()):
            return
        _deny_socket_operation("socket creation", args[1:])
    elif event in _RESOLUTION_EVENTS:
        _deny_socket_operation(event, args)


def _install_offline_socket_guard(config):
    from asyncio.selector_events import BaseSelectorEventLoop

    make_self_pipe = BaseSelectorEventLoop._make_self_pipe

    def make_asyncio_self_pipe(loop):
        # The selector loop uses an anonymous UNIX stream pair to wake itself
        # from another thread (including in-process ASGI TestClient calls).
        token = _in_asyncio_self_pipe.set(True)
        try:
            return make_self_pipe(loop)
        finally:
            _in_asyncio_self_pipe.reset(token)

    # Audit events cover C constructors and resolver aliases. Patch the native
    # socketpair function before collection because it emits no audit event.
    sys.addaudithook(_audit_socket_operation)
    patch = pytest.MonkeyPatch()
    config.add_cleanup(patch.undo)
    patch.setattr(BaseSelectorEventLoop, "_make_self_pipe", make_asyncio_self_pipe)
    if hasattr(_socket, "socketpair"):
        socketpair = _socket.socketpair

        def guarded_socketpair(
            family=_UNIX_STREAM[0] or socket.AF_INET, kind=socket.SOCK_STREAM, proto=0, /
        ):
            pair = (family, kind, proto)
            # An anonymous AF_UNIX stream pair never reaches the network and is
            # what multiprocessing.Pipe()/socket.socketpair() use to talk to a
            # locally spawned worker.  IP socketpairs stay denied.
            if pair != _UNIX_STREAM:
                _deny_socket_operation("socketpair creation", pair)
            return socketpair(*pair)

        patch.setattr(_socket, "socketpair", guarded_socketpair)

    if hasattr(socket, "socketpair"):
        public_socketpair = socket.socketpair

        def guarded_public_socketpair(family=None, type=socket.SOCK_STREAM, proto=0):
            resolved_family = socket.AF_UNIX if family is None else family
            pair = (resolved_family, type, proto)
            if pair != _UNIX_STREAM:
                _deny_socket_operation("socketpair creation", pair)
            # socket.socketpair() wraps the raw pair in socket objects, which
            # raises socket.__new__ events after _socket.socketpair returns.
            token = _in_unix_socketpair.set(True)
            try:
                return public_socketpair(family, type, proto)
            finally:
                _in_unix_socketpair.reset(token)

        patch.setattr(socket, "socketpair", guarded_public_socketpair)


@pytest.fixture(autouse=True)
def _offline_socket_guard(request):
    global _active_socket_violations
    if not _OFFLINE_TESTS:
        yield
        return

    violations = request.node.stash[_socket_violations] = []
    _active_socket_violations = violations
    try:
        yield
    finally:
        _active_socket_violations = None


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    report = yield
    violations = item.stash.get(_socket_violations, None)
    if violations:
        message = violations[0]
        violations.clear()
        # A worker thread or broad exception handler can swallow the denial.
        # Attribute the attempt to the owning test even in that case.
        if message not in report.longreprtext:
            report.longrepr = "\n".join(filter(None, (report.longreprtext, message)))
        report.outcome = "failed"
        if hasattr(report, "wasxfail"):
            del report.wasxfail
    return report


@pytest.fixture(autouse=True)
def _isolated_runtime_dir(tmp_path, monkeypatch, _offline_socket_guard):
    """Keep runtime state (ledgers, queues, locks) inside per-test temp dirs.

    Without this, tests would read and mutate the deployment ``runtime/``
    directory: leftover dedupe entries suppress otherwise-valid test signals,
    and test executions pollute real broker dedupe state.
    """

    monkeypatch.setenv("PRISM_RUNTIME_DIR", str(tmp_path / "runtime"))


def pytest_configure(config):
    config.addinivalue_line("markers", "asyncio: run async tests without requiring pytest-asyncio")
    if _OFFLINE_TESTS:
        _install_offline_socket_guard(config)


def pytest_pyfunc_call(pyfuncitem):
    if "asyncio" not in pyfuncitem.keywords:
        return None

    import asyncio
    import inspect

    testfunction = pyfuncitem.obj
    if not inspect.iscoroutinefunction(testfunction):
        return None

    fixture_args = {name: pyfuncitem.funcargs[name] for name in pyfuncitem._fixtureinfo.argnames}
    asyncio.run(testfunction(**fixture_args))
    return True
