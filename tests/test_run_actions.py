"""Tests for the dcagent-run-actions helper."""

import importlib.machinery
import importlib.util
import os
import socket
import threading
import time

import pytest


def _load_module():
    path = os.path.join(os.path.dirname(__file__), "..", "scripts", "dcagent-run-actions")
    loader = importlib.machinery.SourceFileLoader("dcagent_run_actions", path)
    spec = importlib.util.spec_from_loader("dcagent_run_actions", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


run_actions = _load_module()


def test_find_listen_socket_from_crontab():
    lines = ["DCAGENT_LISTEN_SOCKET=/run/dcagent/custom.sock", "0 * * * * true"]
    assert run_actions._find_listen_socket(lines, {}) == "/run/dcagent/custom.sock"


def test_find_listen_socket_from_crontab_quoted():
    lines = ['DCAGENT_LISTEN_SOCKET="/run/dcagent/custom.sock"']
    assert run_actions._find_listen_socket(lines, {}) == "/run/dcagent/custom.sock"


def test_find_listen_socket_from_env():
    env = {"DCAGENT_LISTEN_SOCKET": "/tmp/override.sock"}
    assert run_actions._find_listen_socket([], env) == "/tmp/override.sock"


def test_find_listen_socket_default():
    assert run_actions._find_listen_socket([], {}) == run_actions.DEFAULT_LISTEN_SOCKET


def test_wait_for_socket_ready(tmp_path):
    path = str(tmp_path / "agent.sock")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(1)
    accepted = threading.Event()

    def _accept():
        conn, _ = server.accept()
        conn.close()
        accepted.set()

    thread = threading.Thread(target=_accept, daemon=True)
    thread.start()
    try:
        assert run_actions._wait_for_socket(path, timeout=2.0) is True
        thread.join(timeout=2.0)
        assert accepted.is_set()
    finally:
        server.close()


def test_wait_for_socket_timeout(tmp_path):
    path = str(tmp_path / "missing.sock")
    start = time.monotonic()
    assert run_actions._wait_for_socket(path, timeout=0.6) is False
    assert time.monotonic() - start >= 0.5


@pytest.mark.parametrize("value,expected", [("abc", "abc"), ('"a b"', "a b"), ("'x'", "x")])
def test_unquote(value, expected):
    assert run_actions._unquote(value) == expected
