"""Tests for the dcagent-send helper script."""

import importlib.util
import os
import socket
import sys
import threading

import pytest

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "examples", "systemd", "dcagent-send")


def load_module():
    from importlib.machinery import SourceFileLoader

    loader = SourceFileLoader("dcagent_send", SCRIPT)
    spec = importlib.util.spec_from_loader("dcagent_send", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_build_alert_line_basic():
    m = load_module()
    assert m.build_alert_line(["disk", "95% full"]) == "alert disk 95% full"
    assert m.build_alert_line("disk", "95% full") == "alert disk 95% full"


def test_build_alert_line_dedup():
    m = load_module()
    assert m.build_alert_line(["--dedup=1h", "disk", "water"]) == "alert --dedup=1h disk water"
    assert m.build_alert_line(["--dedup", "disk", "water"]) == "alert --dedup disk water"


def test_build_alert_line_sanitize():
    m = load_module()
    assert m.build_alert_line(["My Category!", "msg\nline"]) == "alert my-category msg line"
    long_cat = "a" * 100
    line = m.build_alert_line([long_cat])
    assert len(line.split()[1]) <= 64


def test_build_alert_line_invalid():
    m = load_module()
    with pytest.raises(ValueError):
        m.build_alert_line([])
    with pytest.raises(ValueError):
        m.build_alert_line(["--dedupfoo", "cat"])
    with pytest.raises(ValueError):
        m.build_alert_line(["!!!"])


def test_build_status_line():
    m = load_module()
    assert m.build_status_line(["key", "val"]) == "status key val"
    assert m.build_status_line("key", "val") == "status key val"
    assert m.build_status_line(["my key", "v\nx"]) == "status mykey v x"
    with pytest.raises(ValueError):
        m.build_status_line(["key"])
    with pytest.raises(ValueError):
        m.build_status_line(["", "val"])


def test_resolve_socket_env(monkeypatch):
    m = load_module()
    monkeypatch.setenv("DCAGENT_LISTEN_SOCKET", "/tmp/x.sock")
    assert m.resolve_socket() == "/tmp/x.sock"


def test_send_lines_roundtrip(tmp_path):
    m = load_module()
    sock_path = str(tmp_path / "t.sock")
    received = []

    ready = threading.Event()

    def server():
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(sock_path)
        s.listen(1)
        ready.set()
        conn, _ = s.accept()
        data = b""
        while True:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
        received.append(data)
        conn.close()
        s.close()

    t = threading.Thread(target=server, daemon=True)
    t.start()
    assert ready.wait(timeout=5)
    rc = m.send_lines(["alert hi there"], sock_path)
    t.join(timeout=5)
    assert rc == 0
    payload = b"".join(received)
    assert b"alert hi there\n" in payload
    assert payload.endswith(b"quit\n")


def test_send_lines_connect_failure(tmp_path, capsys):
    m = load_module()
    sock_path = str(tmp_path / "missing.sock")
    rc = m.send_lines(["alert hi"], sock_path)
    assert rc != 0
    err = capsys.readouterr().err
    assert "dcagent-send:" in err
    assert sock_path in err


def test_stdin_forwarding(tmp_path):
    m = load_module()
    sock_path = str(tmp_path / "t2.sock")
    received = []

    ready = threading.Event()

    def server():
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(sock_path)
        s.listen(1)
        ready.set()
        conn, _ = s.accept()
        data = b""
        while True:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
        received.append(data)
        conn.close()
        s.close()

    t = threading.Thread(target=server, daemon=True)
    t.start()
    assert ready.wait(timeout=5)
    # invoke main via subprocess-like in-process
    old_stdin = sys.stdin
    try:
        import io

        sys.stdin = io.StringIO("alert a b\nstatus k v\n")
        # monkeypatch resolve_socket by env
        os.environ["DCAGENT_LISTEN_SOCKET"] = sock_path
        rc = m.main([])
    finally:
        sys.stdin = old_stdin
        os.environ.pop("DCAGENT_LISTEN_SOCKET", None)
    t.join(timeout=5)
    assert rc == 0
    payload = b"".join(received)
    assert b"alert a b\n" in payload
    assert b"status k v\n" in payload
    assert payload.endswith(b"quit\n")
