"""Unit tests for agent.py, bot.py and heartbeat.py."""

import os
import pwd
import socket
import struct
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from dcagent.agent import (
    _handle_alert_state,
    _handle_client,
    _peer_allowed,
    _peer_credentials,
    _socket_dispatch,
)
from dcagent.bot import (
    AgentError,
    _add_admin_chat,
    _add_alert_chat,
    _build_parser,
    _ensure_configured,
    _get_account,
    _get_admin_chats,
    _get_alert_chats,
    _get_or_create_admin_chat,
    _get_or_create_alert_chat,
    do_serve,
)

# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def test_parser_defaults(monkeypatch):
    monkeypatch.delenv("DCAGENT_LISTEN_SOCKET", raising=False)
    monkeypatch.delenv("DCAGENT_DOWNLOAD_LIMIT", raising=False)
    parser = _build_parser()
    args = parser.parse_args(["serve"])
    assert args.subcommand == "serve"
    assert args.log_level == "info"
    assert args.listen_socket is None
    assert args.download_limit == 10240


def test_parser_download_limit_cli(monkeypatch):
    monkeypatch.delenv("DCAGENT_DOWNLOAD_LIMIT", raising=False)
    args = _build_parser().parse_args(["serve", "--download-limit", "0"])
    assert args.download_limit == 0


def test_parser_download_limit_env(monkeypatch):
    monkeypatch.setenv("DCAGENT_DOWNLOAD_LIMIT", "2048")
    args = _build_parser().parse_args(["serve"])
    assert args.download_limit == 2048


def test_parser_download_limit_cli_overrides_env(monkeypatch):
    monkeypatch.setenv("DCAGENT_DOWNLOAD_LIMIT", "2048")
    args = _build_parser().parse_args(["serve", "--download-limit", "4096"])
    assert args.download_limit == 4096


def test_parser_init():
    args = _build_parser().parse_args(["init", "DCACCOUNT:https://nine.testrun.org/new"])
    assert args.subcommand == "init"
    assert args.addr == "DCACCOUNT:https://nine.testrun.org/new"
    assert args.password is None


def test_parser_init_force():
    args = _build_parser().parse_args(["init", "--force", "user@example.com"])
    assert args.force is True


def test_parser_init_no_force_default():
    args = _build_parser().parse_args(["init", "user@example.com"])
    assert args.force is False
    args = _build_parser().parse_args(["init", "user@example.com", "secret"])
    assert args.addr == "user@example.com"
    assert args.password == "secret"


def test_parser_config_get():
    args = _build_parser().parse_args(["config", "displayname"])
    assert args.key == "displayname"
    assert args.value is None


def test_parser_config_set():
    args = _build_parser().parse_args(["config", "displayname", "MyBot"])
    assert args.key == "displayname"
    assert args.value == "MyBot"


def test_parser_admin_no_invite():
    args = _build_parser().parse_args(["admin"])
    assert args.subcommand == "admin"
    assert args.invite is None


def test_parser_admin_with_invite():
    args = _build_parser().parse_args(["admin", "https://i.delta.chat/#ABC"])
    assert args.subcommand == "admin"
    assert args.invite == "https://i.delta.chat/#ABC"


def test_parser_serve_socket(monkeypatch):
    monkeypatch.delenv("DCAGENT_LISTEN_SOCKET", raising=False)
    args = _build_parser().parse_args(["serve", "--listen-socket", "/tmp/test.sock"])
    assert args.listen_socket == "/tmp/test.sock"


def test_parser_serve_socket_env_default(monkeypatch):
    monkeypatch.setenv("DCAGENT_LISTEN_SOCKET", "/tmp/env.sock")
    args = _build_parser().parse_args(["serve"])
    assert args.listen_socket == "/tmp/env.sock"


def test_parser_serve_socket_cli_overrides_env(monkeypatch):
    monkeypatch.setenv("DCAGENT_LISTEN_SOCKET", "/tmp/env.sock")
    args = _build_parser().parse_args(["serve", "--listen-socket", "/tmp/cli.sock"])
    assert args.listen_socket == "/tmp/cli.sock"


def test_parser_serve_pipe_path_removed():
    with pytest.raises(SystemExit):
        _build_parser().parse_args(["serve", "--pipe-path", "/tmp/test.pipe"])


def test_parser_serve_listen_addr_removed():
    with pytest.raises(SystemExit):
        _build_parser().parse_args(["serve", "--listen-addr", "0.0.0.0:5000"])


def test_parser_log_file():
    args = _build_parser().parse_args(["--log-file", "/tmp/dc.log", "serve"])
    assert args.log_file == "/tmp/dc.log"


def test_parser_log_file_default():
    args = _build_parser().parse_args(["serve"])
    assert args.log_file is None


# _handle_alert_state
# ---------------------------------------------------------------------------


def test_handle_alert_state_immediate_category():
    """Category "" always sends, bypasses deduplication."""
    alert_map = {}
    result = _handle_alert_state("", "urgent alert", alert_map)
    assert result == "urgent alert"

    # Second call with same message should still send
    result = _handle_alert_state("", "urgent alert", alert_map)
    assert result == "urgent alert"


def test_handle_alert_state_first_alert():
    """First non-empty message should be sent."""
    alert_map = {}
    result = _handle_alert_state("disk", "95% full", alert_map)
    assert result == "disk: 95% full"


def test_handle_alert_state_no_change():
    """Same message should be suppressed."""
    alert_map = {"disk": "95% full"}
    result = _handle_alert_state("disk", "95% full", alert_map)
    assert result is None


def test_handle_alert_state_message_change():
    """Different message should be sent."""
    alert_map = {"disk": "95% full"}
    result = _handle_alert_state("disk", "98% full", alert_map)
    assert result == "disk: 98% full"


def test_handle_alert_state_recovery():
    """Empty message after error should send recovery."""
    alert_map = {"disk": "95% full"}
    result = _handle_alert_state("disk", "", alert_map)
    assert result == "disk: recovered (was: 95% full)"


def test_handle_alert_state_recovery_already_sent():
    """Empty message when already empty should be suppressed."""
    alert_map = {"disk": ""}
    result = _handle_alert_state("disk", "", alert_map)
    assert result is None


def test_handle_alert_state_first_empty():
    """First empty message should be suppressed."""
    alert_map = {}
    result = _handle_alert_state("disk", "", alert_map)
    assert result is None


def test_handle_alert_state_alert_after_recovery():
    """Alert after recovery should send normally."""
    alert_map = {"disk": ""}
    result = _handle_alert_state("disk", "92% full", alert_map)
    assert result == "disk: 92% full"


# ---------------------------------------------------------------------------
# _get_alert_chats / _add_alert_chat
# ---------------------------------------------------------------------------


def test_get_alert_chats_empty():
    rpc = MagicMock()
    rpc.get_config.return_value = None
    assert _get_alert_chats(rpc, accid=1) == []


def test_get_alert_chats_single():
    rpc = MagicMock()
    rpc.get_config.return_value = "42"
    assert _get_alert_chats(rpc, accid=1) == [42]


def test_get_alert_chats_multiple():
    rpc = MagicMock()
    rpc.get_config.return_value = "5,7,9"
    assert _get_alert_chats(rpc, accid=1) == [5, 7, 9]


def test_add_alert_chat_new():
    rpc = MagicMock()
    rpc.get_config.return_value = "5"
    _add_alert_chat(rpc, accid=1, chat_id=7)
    rpc.set_config.assert_called_once_with(1, "ui.alert_chats", "5,7")


def test_add_alert_chat_no_duplicate():
    rpc = MagicMock()
    rpc.get_config.return_value = "5,7"
    _add_alert_chat(rpc, accid=1, chat_id=7)
    rpc.set_config.assert_called_once_with(1, "ui.alert_chats", "5,7")


def test_get_or_create_alert_chat_existing():
    rpc = MagicMock()
    rpc.get_config.return_value = "42"
    chatid = _get_or_create_alert_chat(rpc, accid=1)
    assert chatid == 42
    rpc.create_group_chat.assert_not_called()


def test_get_or_create_alert_chat_creates_new():
    rpc = MagicMock()
    rpc.get_config.return_value = None
    rpc.create_group_chat.return_value = 55
    chatid = _get_or_create_alert_chat(rpc, accid=1)
    assert chatid == 55
    rpc.create_group_chat.assert_called_once_with(1, "Bot alerts", True)
    rpc.set_config.assert_called_once_with(1, "ui.alert_chats", "55")


# ---------------------------------------------------------------------------
# _get_admin_chats / _add_admin_chat / _get_or_create_admin_chat
# ---------------------------------------------------------------------------


def test_get_admin_chats_empty():
    rpc = MagicMock()
    rpc.get_config.return_value = None
    assert _get_admin_chats(rpc, accid=1) == []


def test_get_admin_chats_multiple():
    rpc = MagicMock()
    rpc.get_config.return_value = "3,7"
    assert _get_admin_chats(rpc, accid=1) == [3, 7]


def test_add_admin_chat_new():
    rpc = MagicMock()
    rpc.get_config.return_value = "3"
    _add_admin_chat(rpc, accid=1, chat_id=7)
    rpc.set_config.assert_called_once_with(1, "ui.admin_chats", "3,7")


def test_add_admin_chat_no_duplicate():
    rpc = MagicMock()
    rpc.get_config.return_value = "3,7"
    _add_admin_chat(rpc, accid=1, chat_id=7)
    rpc.set_config.assert_called_once_with(1, "ui.admin_chats", "3,7")


def test_get_or_create_admin_chat_existing():
    rpc = MagicMock()
    rpc.get_config.return_value = "7"
    chatid = _get_or_create_admin_chat(rpc, accid=1)
    assert chatid == 7
    rpc.create_group_chat.assert_not_called()


def test_get_or_create_admin_chat_creates_new():
    rpc = MagicMock()
    rpc.get_config.return_value = None
    rpc.create_group_chat.return_value = 99
    chatid = _get_or_create_admin_chat(rpc, accid=1)
    assert chatid == 99
    rpc.create_group_chat.assert_called_once_with(1, "Bot admins", True)
    rpc.set_config.assert_called_once_with(1, "ui.admin_chats", "99")


# ---------------------------------------------------------------------------
# AgentError / _ensure_configured
# ---------------------------------------------------------------------------


def test_ensure_configured_ok():
    rpc = MagicMock()
    rpc.is_configured.return_value = True
    _ensure_configured(rpc, accid=1)  # should not raise


def test_ensure_configured_raises():
    rpc = MagicMock()
    rpc.is_configured.return_value = False
    with pytest.raises(AgentError, match="not configured"):
        _ensure_configured(rpc, accid=1)


def test_get_account_no_accounts_raises():
    rpc = MagicMock()
    rpc.get_all_account_ids.return_value = []
    with pytest.raises(AgentError, match="No accounts"):
        _get_account(rpc)


# ---------------------------------------------------------------------------
# _socket_dispatch
# ---------------------------------------------------------------------------


def test_socket_dispatch_alert_success():
    """Socket alert dispatch should return ok response."""
    rpc = MagicMock()
    rpc.get_config.return_value = "42"
    alert_map = {}
    result = _socket_dispatch("alert disk 95% full", accid=1, rpc=rpc, status_map={}, alert_map=alert_map)
    assert result == "ok: alert sent"
    assert alert_map == {"disk": "95% full"}
    rpc.send_msg.assert_called_once()


def test_socket_dispatch_alert_suppressed():
    """Repeated alert with no state change should be suppressed."""
    rpc = MagicMock()
    rpc.get_config.return_value = "42"
    alert_map = {"disk": "95% full"}
    result = _socket_dispatch("alert disk 95% full", accid=1, rpc=rpc, status_map={}, alert_map=alert_map)
    assert result == "ok: alert suppressed (no state change)"
    rpc.send_msg.assert_not_called()


def test_socket_dispatch_alert_no_category():
    """Socket alert without category should return error."""
    result = _socket_dispatch("alert", accid=1, rpc=MagicMock(), status_map={}, alert_map={})
    assert result == "error: alert command requires category"


def test_socket_dispatch_alert_no_chats():
    """Socket alert without configured alert chats should return error."""
    rpc = MagicMock()
    rpc.get_config.return_value = None
    alert_map = {}
    result = _socket_dispatch("alert disk 95% full", accid=1, rpc=rpc, status_map={}, alert_map=alert_map)
    assert result == "error: no alert chats configured"
    assert alert_map == {}
    rpc.send_msg.assert_not_called()


def test_socket_dispatch_status_success():
    """Socket status dispatch should return ok response."""
    rpc = MagicMock()
    status_map = {}
    result = _socket_dispatch("status cpu 45%", accid=1, rpc=rpc, status_map=status_map, alert_map={})
    assert result == "ok: status updated"
    assert status_map["cpu"] == "45%"
    rpc.set_config.assert_called_once_with(1, "selfstatus", "45%")


def test_socket_dispatch_status_missing_args():
    """Socket status without key and value should return error."""
    result = _socket_dispatch("status", accid=1, rpc=MagicMock(), status_map={}, alert_map={})
    assert result == "error: status command requires a key and value"


def test_socket_dispatch_unknown_command():
    """Socket dispatch with unknown command should return error."""
    result = _socket_dispatch("unknown test", accid=1, rpc=MagicMock(), status_map={}, alert_map={})
    assert result == "error: unknown command 'unknown'"


# Chat command handlers
def test_on_version_sends_version_string(monkeypatch):
    """Chat /version command should send version string."""
    from dcagent.agent import _on_version

    monkeypatch.setattr("dcagent.bot._get_admin_chats", lambda rpc, accid: [42])
    bot = MagicMock()
    event = MagicMock()
    event.msg.chat_id = 42

    _on_version(bot, accid=1, event=event)

    bot.rpc.send_msg.assert_called_once()
    call_args = bot.rpc.send_msg.call_args[0]
    assert call_args[0] == 1  # accid
    assert call_args[1] == 42  # chat_id
    msg_data = call_args[2]
    assert "dcagent" in msg_data.text


def test_on_help_includes_version_command(monkeypatch):
    """Chat /help command should list /version command."""
    from dcagent.agent import _on_help

    monkeypatch.setattr("dcagent.bot._get_admin_chats", lambda rpc, accid: [42])
    bot = MagicMock()
    bot.rpc.get_config.return_value = "TestBot"
    event = MagicMock()
    event.msg.chat_id = 42

    _on_help(bot, accid=1, event=event)

    bot.rpc.send_msg.assert_called_once()
    call_args = bot.rpc.send_msg.call_args[0]
    msg_data = call_args[2]
    assert "/version" in msg_data.text
    assert "admin-only" in msg_data.text


def test_on_ping_responds_with_pong(monkeypatch):
    """Chat /ping command should respond with pong."""
    from dcagent.agent import _on_ping

    monkeypatch.setattr("dcagent.bot._get_admin_chats", lambda rpc, accid: [42])
    bot = MagicMock()
    event = MagicMock()
    event.msg.chat_id = 42

    _on_ping(bot, accid=1, event=event)

    bot.rpc.send_msg.assert_called_once()
    call_args = bot.rpc.send_msg.call_args[0]
    assert call_args[0] == 1  # accid
    assert call_args[1] == 42  # chat_id
    msg_data = call_args[2]
    assert "Pong" in msg_data.text or "🏓" in msg_data.text


@pytest.mark.parametrize(
    "handler_name,cmd",
    [
        ("_on_help", "/help"),
        ("_on_ping", "/ping"),
        ("_on_version", "/version"),
    ],
)
def test_non_admin_commands_rejected(monkeypatch, handler_name, cmd):
    """Non-admin chats must be rejected for /help, /ping and /version."""
    import dcagent.agent as agent

    monkeypatch.setattr("dcagent.bot._get_admin_chats", lambda rpc, accid: [42])
    bot = MagicMock()
    event = MagicMock()
    event.msg.chat_id = 99  # not in admin chats

    getattr(agent, handler_name)(bot, accid=1, event=event)

    bot.rpc.send_msg.assert_called_once()
    call_args = bot.rpc.send_msg.call_args[0]
    assert call_args[1] == 99
    assert call_args[2].text == f"❌ Only admins can use {cmd}"


# Testmode socket commands
def test_socket_dispatch_dcmsg_requires_testmode():
    """dcmsg command should be rejected when testmode is False."""
    import dcagent.agent as agent

    rpc = MagicMock()
    original_testmode = agent._testmode
    try:
        agent._testmode = False
        result = _socket_dispatch("dcmsg hello", accid=1, rpc=rpc, status_map={}, alert_map={})
        assert result == "error: unknown command 'dcmsg'"
    finally:
        agent._testmode = original_testmode


def test_socket_dispatch_dcmsg_with_testmode():
    """dcmsg command should send to admin chats when testmode is True."""
    import dcagent.agent as agent
    from dcagent import bot

    rpc = MagicMock()
    rpc.get_config.return_value = "10,20"  # Two admin chats

    # Mock the _get_admin_chats function
    original_get_admin_chats = bot._get_admin_chats
    original_testmode = agent._testmode
    bot._get_admin_chats = MagicMock(return_value=[10, 20])

    try:
        agent._testmode = True
        result = _socket_dispatch("dcmsg test message", accid=1, rpc=rpc, status_map={}, alert_map={})
        assert result == "ok: sent to 2 admin chat(s)"
        # Verify send_msg was called for each admin chat
        assert rpc.send_msg.call_count == 2
    finally:
        bot._get_admin_chats = original_get_admin_chats
        agent._testmode = original_testmode


def test_socket_dispatch_dcmsg_requires_message():
    """dcmsg command should require a message argument."""
    import dcagent.agent as agent

    rpc = MagicMock()
    original_testmode = agent._testmode
    try:
        agent._testmode = True
        result = _socket_dispatch("dcmsg", accid=1, rpc=rpc, status_map={}, alert_map={})
        assert result == "error: dcmsg requires a message"
    finally:
        agent._testmode = original_testmode


def test_socket_dispatch_dcmsg_no_admin_chats():
    """dcmsg command should fail if no admin chats are configured."""
    import dcagent.agent as agent
    from dcagent import bot

    rpc = MagicMock()

    # Mock the _get_admin_chats function to return empty list
    original_get_admin_chats = bot._get_admin_chats
    original_testmode = agent._testmode
    bot._get_admin_chats = MagicMock(return_value=[])

    try:
        agent._testmode = True
        result = _socket_dispatch("dcmsg test", accid=1, rpc=rpc, status_map={}, alert_map={})
        assert result == "error: no admin chats configured"
    finally:
        bot._get_admin_chats = original_get_admin_chats
        agent._testmode = original_testmode


def test_parser_testmode_flag():
    """Parser should accept --testmode flag on serve command."""
    parser = _build_parser()
    args = parser.parse_args(["serve", "--testmode"])
    assert args.testmode is True


def test_parser_testmode_default():
    """Parser --testmode should default to False."""
    parser = _build_parser()
    args = parser.parse_args(["serve"])
    assert args.testmode is False


def test_do_serve_forwards_listen_socket(monkeypatch):
    """do_serve should forward --listen-socket and other options to run_bot."""
    from argparse import Namespace

    import dcagent.bot as bot_module

    rpc = MagicMock()
    rpc.get_all_account_ids.return_value = [1]
    rpc.is_configured.return_value = True
    run_bot = MagicMock()
    monkeypatch.setattr(bot_module, "run_bot", run_bot)
    args = Namespace(listen_socket="/tmp/dcagent.sock", heartbeat=30, testmode=True, download_limit=10240)

    do_serve(rpc, args)

    rpc.set_config.assert_called_once_with(1, "download_limit", "10240")
    run_bot.assert_called_once_with(rpc, 1, "/tmp/dcagent.sock", 30, True)


def test_do_serve_sets_custom_download_limit(monkeypatch):
    """do_serve should apply --download-limit to the account config."""
    from argparse import Namespace

    import dcagent.bot as bot_module

    rpc = MagicMock()
    rpc.get_all_account_ids.return_value = [1]
    rpc.is_configured.return_value = True
    monkeypatch.setattr(bot_module, "run_bot", MagicMock())
    args = Namespace(listen_socket=None, heartbeat=60, testmode=False, download_limit=0)

    do_serve(rpc, args)

    rpc.set_config.assert_called_once_with(1, "download_limit", "0")


# ---------------------------------------------------------------------------
# Socket hardening
# ---------------------------------------------------------------------------


class _FakeCredConn:
    def __init__(self, creds=None, error=None):
        self.creds = creds
        self.error = error

    def getsockopt(self, level, opt, size):
        if self.error:
            raise self.error
        return self.creds


class _FakeSocket:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.sent = []
        self.closed = False

    def recv(self, size):
        return self.chunks.pop(0) if self.chunks else b""

    def sendall(self, data):
        self.sent.append(data)

    def close(self):
        self.closed = True


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="SO_PEERCRED unavailable")
def test_peer_credentials_unpacks_pid_uid_gid():
    conn = _FakeCredConn(creds=struct.pack("3i", 1234, 1000, 1001))
    assert _peer_credentials(conn) == (1234, 1000, 1001)


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="SO_PEERCRED unavailable")
def test_peer_allowed_own_uid_and_root(monkeypatch):
    monkeypatch.setattr("dcagent.agent._peer_in_group", lambda uid, gid: False)
    assert _peer_allowed(_FakeCredConn(struct.pack("3i", 1, 1000, 1000)), expected_uid=1000)
    assert _peer_allowed(_FakeCredConn(struct.pack("3i", 1, 0, 0)), expected_uid=1000)
    assert not _peer_allowed(_FakeCredConn(struct.pack("3i", 1, 999, 999)), expected_uid=1000)


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="SO_PEERCRED unavailable")
def test_peer_allowed_group_member(monkeypatch):
    monkeypatch.setattr("dcagent.agent._peer_in_group", lambda uid, gid: True)
    assert _peer_allowed(_FakeCredConn(struct.pack("3i", 1, 999, 1000)), expected_uid=1000)


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="SO_PEERCRED unavailable")
def test_peer_allowed_rejects_non_member(monkeypatch):
    monkeypatch.setattr("dcagent.agent._peer_in_group", lambda uid, gid: False)
    assert not _peer_allowed(_FakeCredConn(struct.pack("3i", 1, 999, 1000)), expected_uid=1000)


def test_peer_in_group_primary_and_supplementary(monkeypatch):
    import dcagent.agent as agent

    monkeypatch.setattr(os, "getgid", lambda: 1000)
    # Primary group matches.
    assert agent._peer_in_group(999, 1000) is True
    # Supplementary group matches.
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="someone"))
    monkeypatch.setattr(os, "getgrouplist", lambda name, gid: [2000, 1000])
    assert agent._peer_in_group(999, 2000) is True
    # Not a member.
    monkeypatch.setattr(os, "getgrouplist", lambda name, gid: [2000])
    assert agent._peer_in_group(999, 2000) is False


def test_peer_in_group_fails_closed_on_unknown_user(monkeypatch):
    import dcagent.agent as agent

    monkeypatch.setattr(os, "getgid", lambda: 1000)

    def _unknown(uid):
        raise KeyError(uid)

    monkeypatch.setattr(pwd, "getpwuid", _unknown)
    assert agent._peer_in_group(999, 2000) is False


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="SO_PEERCRED unavailable")
def test_peer_allowed_rejects_when_credentials_unavailable():
    assert not _peer_allowed(_FakeCredConn(error=OSError("failed")), expected_uid=1000)
    assert not _peer_allowed(_FakeCredConn(creds=b"short"), expected_uid=1000)


def test_handle_client_rejects_overlong_line():
    conn = _FakeSocket([b"x" * 5000 + b"\n"])
    _handle_client(conn, 1, MagicMock(), {}, {})
    assert conn.closed
    assert conn.sent == [b"error: line too long\n"]


def test_handle_client_rejects_overlong_unterminated_line():
    conn = _FakeSocket([b"x" * 5000])
    _handle_client(conn, 1, MagicMock(), {}, {})
    assert conn.closed
    assert conn.sent == [b"error: line too long\n"]


def test_handle_client_limits_commands_per_connection():
    conn = _FakeSocket([b"unknown x\n" * 65])
    _handle_client(conn, 1, MagicMock(), {}, {})
    assert conn.closed
    assert len(conn.sent) == 65
    assert conn.sent[-1] == b"error: too many commands\n"


def test_handle_client_processes_lines_and_quit():
    conn = _FakeSocket([b"unknown x\nquit\n"])
    _handle_client(conn, 1, MagicMock(), {}, {})
    assert conn.closed
    assert conn.sent == [b"error: unknown command 'unknown'\n", b"ok: goodbye\n"]


# ---------------------------------------------------------------------------
# Heartbeat sender authentication and state bound
# ---------------------------------------------------------------------------


def _make_heartbeat_handler(state, sender_addr="real@example.com"):
    from dcagent.heartbeat import HeartbeatState

    assert isinstance(state, HeartbeatState)
    handler = state.make_handler()
    bot = MagicMock()
    bot.rpc.get_config.return_value = "7"
    event = MagicMock()
    event.msg.chat_id = 7
    event.msg.from_id = 101
    event.msg.text = "tick spoofed@example.com 5"
    return handler, bot, event


def test_heartbeat_uses_sender_address_not_payload():
    from dcagent.heartbeat import HeartbeatState

    state = HeartbeatState()
    handler, bot, event = _make_heartbeat_handler(state)
    bot.rpc.get_contact.return_value = SimpleNamespace(address="real@example.com")

    handler(bot, 1, event)

    bot.rpc.get_contact.assert_called_once_with(1, 101)
    assert list(state.last_seen) == ["real@example.com"]
    assert "spoofed@example.com" not in state.last_seen


def test_heartbeat_ignores_non_heartbeat_chat():
    from dcagent.heartbeat import HeartbeatState

    state = HeartbeatState()
    handler, bot, event = _make_heartbeat_handler(state)
    event.msg.chat_id = 999

    handler(bot, 1, event)

    bot.rpc.get_contact.assert_not_called()
    assert state.last_seen == {}


def test_heartbeat_handles_contact_lookup_error():
    from dcagent.heartbeat import HeartbeatState

    state = HeartbeatState()
    handler, bot, event = _make_heartbeat_handler(state)
    bot.rpc.get_contact.side_effect = RuntimeError("contact not found")

    handler(bot, 1, event)

    assert state.last_seen == {}


def test_heartbeat_last_seen_bound_evicts_oldest():
    from dcagent.heartbeat import MAX_TRACKED_NODES, HeartbeatState

    state = HeartbeatState()
    for i in range(MAX_TRACKED_NODES):
        state._mark_seen(f"node{i}@example.com")
    assert len(state.last_seen) == MAX_TRACKED_NODES

    state._mark_seen("new@example.com")

    assert len(state.last_seen) == MAX_TRACKED_NODES
    assert "node0@example.com" not in state.last_seen
    assert "node1@example.com" in state.last_seen
    assert "new@example.com" in state.last_seen
