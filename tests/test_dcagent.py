"""Unit tests for agent.py, bot.py and heartbeat.py."""

import io
import os
import pwd
import queue
import re
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from deltachat2 import ChatType, EventType, JsonRpcError, SpecialContactId

from dcagent.agent import (
    AlertState,
    StatusState,
    _handle_client,
    _parse_alert_args,
    _peer_allowed,
    _peer_credentials,
    _reply,
    _socket_dispatch,
    parse_duration,
)
from dcagent.bot import (
    _CHAT_LIST_CACHE,
    AgentError,
    _add_admin_chat,
    _add_alert_chat,
    _build_parser,
    _ensure_configured,
    _ensure_group_chat,
    _get_account,
    _get_admin_chats,
    _get_alert_chats,
    _get_alert_targets,
    _get_or_create_admin_chat,
    _get_or_create_alert_chat,
    _print_invite_link,
    _qr_inverted,
    _render_qr_tty,
    do_admin,
    do_alert,
    do_heartbeat,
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


# AlertState / dedup
# ---------------------------------------------------------------------------


def test_alert_state_first_alert():
    """First non-empty message should be sent."""
    alerts = AlertState()
    text, reason, new_message = alerts.evaluate("disk", "95% full", 0.0, 1.0)
    assert text == "disk: 95% full"
    assert reason is None
    assert new_message == "95% full"


def test_alert_state_no_change_default_suppresses():
    """Same message should be suppressed when the default (infinite) throttle applies."""
    alerts = AlertState()
    alerts.messages["disk"] = "95% full"
    alerts.sent_at["disk"] = 100.0
    text, reason, new_message = alerts.evaluate("disk", "95% full", float("inf"), 101.0)
    assert text is None
    assert reason == "deduplicated"
    assert new_message == "95% full"


def test_alert_state_repeat_throttle_allows_after_interval():
    """Repeat throttle re-sends an unchanged message once the interval elapsed."""
    alerts = AlertState()
    alerts.messages["disk"] = "95% full"
    alerts.sent_at["disk"] = 100.0
    text, reason, _ = alerts.evaluate("disk", "95% full", 3600.0, 100.0 + 3599)
    assert text is None
    assert reason == "deduplicated"
    text, reason, _ = alerts.evaluate("disk", "95% full", 3600.0, 100.0 + 3600)
    assert text == "disk: 95% full"


def test_alert_state_repeat_throttle_disabled_sends_repeats():
    """dedup=0 sends identical repeats every time."""
    alerts = AlertState()
    alerts.messages["disk"] = "95% full"
    alerts.sent_at["disk"] = 100.0
    text, _, _ = alerts.evaluate("disk", "95% full", 0.0, 101.0)
    assert text == "disk: 95% full"


def test_alert_state_message_change_bypasses_throttle():
    """A changed message sends immediately even inside the throttle window."""
    alerts = AlertState()
    alerts.messages["disk"] = "95% full"
    alerts.sent_at["disk"] = 100.0
    text, _, new_message = alerts.evaluate("disk", "98% full", 3600.0, 101.0)
    assert text == "disk: 98% full"
    assert new_message == "98% full"


def test_alert_state_recovery():
    """Empty message after error should send recovery, ignoring the throttle."""
    alerts = AlertState()
    alerts.messages["disk"] = "95% full"
    alerts.sent_at["disk"] = 100.0
    text, reason, new_message = alerts.evaluate("disk", "", 3600.0, 101.0)
    assert text == "disk: recovered (was: 95% full)"
    assert reason is None
    assert new_message == ""


def test_alert_state_recovery_already_sent():
    """Empty message when already empty should be suppressed."""
    alerts = AlertState()
    alerts.messages["disk"] = ""
    text, reason, _ = alerts.evaluate("disk", "", 0.0, 1.0)
    assert text is None
    assert reason == "no state change"


def test_alert_state_first_empty():
    """First empty message should be suppressed."""
    alerts = AlertState()
    text, reason, _ = alerts.evaluate("disk", "", 0.0, 1.0)
    assert text is None
    assert reason == "no state change"


def test_alert_state_alert_after_recovery():
    """Alert after recovery should send normally."""
    alerts = AlertState()
    alerts.messages["disk"] = ""
    text, _, _ = alerts.evaluate("disk", "92% full", 0.0, 1.0)
    assert text == "disk: 92% full"


def test_alert_state_global_per_minute_cap():
    alerts = AlertState(max_per_minute=2, max_per_hour=0)
    assert alerts.evaluate("a", "m", 0.0, 1.0)[0] is not None
    alerts.commit("a", "m", 1.0, sent=True)
    assert alerts.evaluate("b", "m", 0.0, 2.0)[0] is not None
    alerts.commit("b", "m", 2.0, sent=True)
    text, reason, _ = alerts.evaluate("c", "m", 0.0, 3.0)
    assert text is None
    assert reason == "global rate limit"


def test_alert_state_global_per_hour_cap():
    alerts = AlertState(max_per_minute=0, max_per_hour=1)
    assert alerts.evaluate("a", "m", 0.0, 1.0)[0] is not None
    alerts.commit("a", "m", 1.0, sent=True)
    text, reason, _ = alerts.evaluate("b", "m", 0.0, 61.0)
    assert text is None
    assert reason == "global rate limit"


def test_alert_state_commit_records_send_time():
    alerts = AlertState()
    alerts.commit("disk", "95% full", 10.0, sent=True)
    assert alerts.messages["disk"] == "95% full"
    assert alerts.sent_at["disk"] == 10.0
    assert list(alerts.history) == [10.0]


def test_alert_state_suppressed_commit_keeps_send_time():
    alerts = AlertState()
    alerts.commit("disk", "95% full", 10.0, sent=True)
    alerts.commit("disk", "96% full", 11.0, sent=False)
    assert alerts.messages["disk"] == "96% full"
    assert alerts.sent_at["disk"] == 10.0


# parse_duration / format_duration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        (0, 0.0),
        (30, 30.0),
        ("30", 30.0),
        ("30s", 30.0),
        ("5m", 300.0),
        ("1h", 3600.0),
        ("1h30m", 5400.0),
        ("1.5h", 5400.0),
        ("2d", 172800.0),
    ],
)
def test_parse_duration_valid(value, expected):
    assert parse_duration(value) == expected


@pytest.mark.parametrize("value", [None, "", "abc", "-5", "1x", True, [], {}])
def test_parse_duration_invalid(value):
    assert parse_duration(value) is None


def test_parse_alert_args_plain():
    assert _parse_alert_args("disk 95% full") == ("disk", "95% full", None, None)


def test_parse_alert_args_dedup():
    assert _parse_alert_args("--dedup=1h disk water") == ("disk", "water", 3600.0, None)


def test_parse_alert_args_dedup_zero():
    assert _parse_alert_args("--dedup=0 disk water") == ("disk", "water", 0.0, None)


def test_parse_alert_args_dedup_without_value():
    assert _parse_alert_args("--dedup disk water") == ("disk", "water", 0.0, None)


def test_parse_alert_args_invalid_dedup():
    category, message, dedup, error = _parse_alert_args("--dedup=nope disk water")
    assert category == ""
    assert error == "error: invalid dedup duration 'nope'"


def test_parse_alert_args_unknown_option():
    _, _, _, error = _parse_alert_args("--bogus disk water")
    assert error == "error: unknown alert option '--bogus'"


def test_parse_alert_args_missing_category():
    assert _parse_alert_args("") == ("", "", None, "error: alert command requires category")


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


def test_get_alert_chats_skips_invalid_token(caplog):
    rpc = MagicMock()
    rpc.get_config.return_value = "5,abc,7"
    with caplog.at_level("WARNING"):
        chats = _get_alert_chats(rpc, accid=1)
    assert chats == [5, 7]
    assert "abc" in caplog.text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", []),
        ("abc", []),
        ("5,,7", [5, 7]),
        ("5, 6 ,x", [5, 6]),
        ("-3", [-3]),
    ],
)
def test_get_alert_chats_malformed_values(raw, expected):
    rpc = MagicMock()
    rpc.get_config.return_value = raw
    assert _get_alert_chats(rpc, accid=1) == expected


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
# _get_alert_targets
# ---------------------------------------------------------------------------


def test_get_alert_targets_prefers_alert_chats():
    rpc = MagicMock()
    config = {"ui.admin_chats": "3,4", "ui.alert_chats": "42,43"}
    rpc.get_config.side_effect = lambda accid, key: config.get(key, "")
    assert _get_alert_targets(rpc, accid=1) == [42, 43]


def test_get_alert_targets_falls_back_to_first_admin_chat():
    rpc = MagicMock()
    config = {"ui.admin_chats": "3,4", "ui.alert_chats": ""}
    rpc.get_config.side_effect = lambda accid, key: config.get(key, "")
    assert _get_alert_targets(rpc, accid=1) == [3]


def test_get_alert_targets_empty_without_chats():
    rpc = MagicMock()
    rpc.get_config.return_value = ""
    assert _get_alert_targets(rpc, accid=1) == []


# ---------------------------------------------------------------------------
# AgentError / _ensure_configured
# ---------------------------------------------------------------------------


def test_ensure_configured_ok():
    rpc = MagicMock()
    rpc.is_configured.return_value = True
    _ensure_configured(rpc, accid=1)  # should not raise


def test_ensure_configured_raises(caplog):
    rpc = MagicMock()
    rpc.is_configured.return_value = False
    with caplog.at_level("WARNING"):
        with pytest.raises(AgentError, match="not configured"):
            _ensure_configured(rpc, accid=1)
    assert "Delta Chat account not configured" in caplog.text


def test_get_account_no_accounts_raises(caplog):
    rpc = MagicMock()
    rpc.get_all_account_ids.return_value = []
    with caplog.at_level("WARNING"):
        with pytest.raises(AgentError, match="No accounts"):
            _get_account(rpc)
    assert "no Delta Chat account registered" in caplog.text


# ---------------------------------------------------------------------------
# _socket_dispatch
# ---------------------------------------------------------------------------


def _dispatch_state():
    return AlertState(), StatusState()


def _dispatch(line, rpc, status_map=None, alerts=None, status_state=None):
    return _socket_dispatch(
        line,
        accid=1,
        rpc=rpc,
        status_map={} if status_map is None else status_map,
        alerts=AlertState() if alerts is None else alerts,
        status_state=StatusState() if status_state is None else status_state,
    )


def test_socket_dispatch_alert_success():
    """Socket alert dispatch should return ok response."""
    rpc = MagicMock()
    rpc.get_config.return_value = "42"
    alerts, status_state = _dispatch_state()
    result = _dispatch("alert disk 95% full", rpc, alerts=alerts, status_state=status_state)
    assert result == "ok: alert sent"
    assert alerts.messages == {"disk": "95% full"}
    rpc.send_msg.assert_called_once()


def test_socket_dispatch_alert_suppressed():
    """Repeated alert with no state change should be suppressed."""
    rpc = MagicMock()
    rpc.get_config.return_value = "42"
    alerts, status_state = _dispatch_state()
    alerts.messages["disk"] = "95% full"
    alerts.sent_at["disk"] = time.monotonic()
    result = _dispatch("alert disk 95% full", rpc, alerts=alerts, status_state=status_state)
    assert result == "ok: alert suppressed (deduplicated)"
    rpc.send_msg.assert_not_called()


def test_socket_dispatch_alert_dedup_option():
    """--dedup=0 sends an identical repeat."""
    rpc = MagicMock()
    rpc.get_config.return_value = "42"
    alerts, status_state = _dispatch_state()
    alerts.messages["disk"] = "95% full"
    result = _dispatch("alert --dedup=0 disk 95% full", rpc, alerts=alerts, status_state=status_state)
    assert result == "ok: alert sent"
    rpc.send_msg.assert_called_once()


def test_socket_dispatch_alert_invalid_dedup():
    rpc = MagicMock()
    alerts, status_state = _dispatch_state()
    result = _dispatch("alert --dedup=nope disk 95%", rpc, alerts=alerts, status_state=status_state)
    assert result == "error: invalid dedup duration 'nope'"
    rpc.send_msg.assert_not_called()


def test_socket_dispatch_alert_no_category():
    """Socket alert without category should return error."""
    result = _dispatch("alert", MagicMock())
    assert result == "error: alert command requires category"


def test_socket_dispatch_alert_no_chats():
    """Socket alert without configured admin or alert chats should return error."""
    rpc = MagicMock()
    rpc.get_config.return_value = None
    alerts, status_state = _dispatch_state()
    result = _dispatch("alert disk 95% full", rpc, alerts=alerts, status_state=status_state)
    assert result == "error: no admin or alert chats configured"
    assert alerts.messages == {}
    rpc.send_msg.assert_not_called()


def test_socket_dispatch_alert_falls_back_to_first_admin_chat():
    """Without alert chats, socket alerts go to the first admin chat."""
    rpc = MagicMock()
    config = {"ui.admin_chats": "5,7", "ui.alert_chats": ""}
    rpc.get_config.side_effect = lambda accid, key: config.get(key, "")
    alerts, status_state = _dispatch_state()
    result = _dispatch("alert disk 95% full", rpc, alerts=alerts, status_state=status_state)
    assert result == "ok: alert sent"
    assert rpc.send_msg.call_count == 1
    assert rpc.send_msg.call_args.args[1] == 5
    assert "disk" in alerts.sent_at


def test_socket_dispatch_alert_send_failure_not_marked_sent():
    """A failed send is remembered but not marked sent, so a retry resends."""
    rpc = MagicMock()
    rpc.get_config.return_value = "42"
    rpc.send_msg.side_effect = RuntimeError("boom")
    alerts, status_state = _dispatch_state()
    result = _dispatch("alert disk 95% full", rpc, alerts=alerts, status_state=status_state)
    assert result == "error: failed to send alert to any chat"
    assert "disk" not in alerts.sent_at
    assert alerts.messages == {"disk": "95% full"}

    rpc.send_msg.side_effect = None
    rpc.send_msg.reset_mock()
    retry = _dispatch("alert disk 95% full", rpc, alerts=alerts, status_state=status_state)
    assert retry == "ok: alert sent"
    rpc.send_msg.assert_called_once()


def test_socket_dispatch_alert_partial_send_failure():
    """Success to one of two chats records the send and returns ok."""
    rpc = MagicMock()
    rpc.get_config.return_value = "42,43"
    rpc.send_msg.side_effect = [None, RuntimeError("boom")]
    alerts, status_state = _dispatch_state()
    result = _dispatch("alert disk 95% full", rpc, alerts=alerts, status_state=status_state)
    assert result == "ok: alert sent"
    assert "disk" in alerts.sent_at
    assert rpc.send_msg.call_count == 2


def test_socket_dispatch_status_success(monkeypatch):
    """Socket status dispatch should return ok response."""
    import dcagent.agent as agent

    monkeypatch.setattr(agent, "_last_selfstatus", {})
    rpc = MagicMock()
    status_map = {}
    alerts, status_state = _dispatch_state()
    result = _dispatch("status cpu 45%", rpc, status_map=status_map, alerts=alerts, status_state=status_state)
    assert result == "ok: status updated"
    assert status_map["cpu"] == "45%"
    rpc.set_config.assert_called_once_with(1, "selfstatus", "45%")


def test_socket_dispatch_status_throttled(monkeypatch):
    """Status updates for the same key are throttled by default."""
    import dcagent.agent as agent

    monkeypatch.setattr(agent, "_last_selfstatus", {})
    rpc = MagicMock()
    status_map = {}
    alerts, status_state = _dispatch_state()
    first = _dispatch("status cpu 45%", rpc, status_map=status_map, alerts=alerts, status_state=status_state)
    second = _dispatch("status cpu 50%", rpc, status_map=status_map, alerts=alerts, status_state=status_state)
    assert first == "ok: status updated"
    assert second == "ok: status throttled"
    assert status_map == {"cpu": "45%"}
    rpc.set_config.assert_called_once()


def test_socket_dispatch_status_first_update_on_fresh_boot(monkeypatch):
    """A small monotonic clock (fresh boot) must not throttle the first update."""
    import dcagent.agent as agent

    monkeypatch.setattr(agent.time, "monotonic", lambda: 5.0)
    monkeypatch.setattr(agent, "_last_selfstatus", {})
    rpc = MagicMock()
    status_map = {}
    result = _dispatch("status cpu 45%", rpc, status_map=status_map)
    assert result == "ok: status updated"
    rpc.set_config.assert_called_once()


def test_alert_state_unsent_remembered_message_sends():
    """A remembered message that was never sent is not treated as a repeat."""
    alerts = AlertState()
    alerts.messages["disk"] = "95% full"
    text, reason, _ = alerts.evaluate("disk", "95% full", 3600.0, 5.0)
    assert text == "disk: 95% full"
    assert reason is None


def test_alert_state_repeat_throttle_on_fresh_boot():
    """The repeat interval must be measured from the last send, not from boot."""
    alerts = AlertState()
    alerts.messages["disk"] = "95% full"
    alerts.sent_at["disk"] = 5.0
    text, reason, _ = alerts.evaluate("disk", "95% full", 3600.0, 5.0 + 3599)
    assert text is None
    assert reason == "deduplicated"
    text, _, _ = alerts.evaluate("disk", "95% full", 3600.0, 5.0 + 3600)
    assert text == "disk: 95% full"


def test_socket_dispatch_status_missing_args():
    """Socket status without key and value should return error."""
    result = _dispatch("status", MagicMock())
    assert result == "error: status command requires a key and value"


def test_socket_dispatch_unknown_command():
    """Socket dispatch with unknown command should return error."""
    result = _dispatch("unknown test", MagicMock())
    assert result == "error: unknown command 'unknown'"


# Chat command handlers
def test_on_version_sends_version_string(monkeypatch):
    """Chat /version command should send version string."""
    from dcagent.agent import _on_version

    monkeypatch.setattr("dcagent.bot._is_authorized_admin", lambda rpc, accid, chat_id, from_id: True)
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

    monkeypatch.setattr("dcagent.bot._is_authorized_admin", lambda rpc, accid, chat_id, from_id: True)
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

    monkeypatch.setattr("dcagent.bot._is_authorized_admin", lambda rpc, accid, chat_id, from_id: True)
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
def test_non_admin_sender_rejected(monkeypatch, handler_name, cmd):
    """Non-admin senders must be rejected for /help, /ping and /version."""
    import dcagent.agent as agent

    monkeypatch.setattr("dcagent.bot._is_authorized_admin", lambda rpc, accid, chat_id, from_id: False)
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
        result = _dispatch("dcmsg hello", rpc=rpc)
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
        result = _dispatch("dcmsg test message", rpc=rpc)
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
        result = _dispatch("dcmsg", rpc=rpc)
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
        result = _dispatch("dcmsg test", rpc=rpc)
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
# run_bot startup
# ---------------------------------------------------------------------------


class _StopRunBot(BaseException):
    pass


def _invoke_run_bot(monkeypatch, *, admin="", alert="", heartbeat=""):
    """Run agent.run_bot with mocked rpc/config; stop at Bot.run_forever."""
    import dcagent.agent as agent
    import dcagent.bot as bot_module

    config = {
        "ui.admin_chats": admin,
        "ui.alert_chats": alert,
        "ui.heartbeat_chats": heartbeat,
        "displayname": "TestBot",
    }
    rpc = MagicMock()
    rpc.get_config.side_effect = lambda accid, key: config.get(key, "")
    rpc.list_transports.return_value = [{"addr": "bot@example.com"}]

    hb_state = MagicMock()
    monkeypatch.setattr(agent._heartbeat, "HeartbeatState", MagicMock(return_value=hb_state))
    monkeypatch.setattr(bot_module, "_refresh_admin_roster", lambda rpc, accid, force=False: set())

    def _stop_run_forever(self, accid):
        raise _StopRunBot()

    monkeypatch.setattr(agent.Bot, "run_forever", _stop_run_forever)

    try:
        agent.run_bot(rpc, 1, listen_socket="", heartbeat_interval=30, testmode=False)
    except _StopRunBot:
        pass
    return rpc, hb_state


def test_run_bot_requires_admin_or_alert_chat(monkeypatch):
    with pytest.raises(AgentError, match="no admin or alert chat"):
        _invoke_run_bot(monkeypatch, admin="", alert="")


def test_run_bot_alert_only_warns_about_missing_admin_chat(monkeypatch, caplog):
    with caplog.at_level("WARNING", logger="dcagent.agent"):
        rpc, _ = _invoke_run_bot(monkeypatch, admin="", alert="42")
    assert "no admin chat registered" in caplog.text
    rpc.send_msg.assert_called_once()
    assert rpc.send_msg.call_args.args[1] == 42


def test_run_bot_starts_heartbeat_when_chat_configured(monkeypatch, caplog):
    with caplog.at_level("INFO", logger="dcagent.agent"):
        _, hb_state = _invoke_run_bot(monkeypatch, admin="7", alert="42", heartbeat="9")
    hb_state.start.assert_called_once()
    assert "Heartbeat interval: 30s" in caplog.text


def test_run_bot_skips_heartbeat_without_heartbeat_chat(monkeypatch, caplog):
    with caplog.at_level("INFO", logger="dcagent.agent"):
        _, hb_state = _invoke_run_bot(monkeypatch, admin="7", alert="42")
    hb_state.start.assert_not_called()
    assert "Heartbeat disabled" in caplog.text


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
    _handle_client(conn, 1, MagicMock(), {}, AlertState(), StatusState())
    assert conn.closed
    assert conn.sent == [b"error: line too long\n"]


def test_handle_client_rejects_overlong_unterminated_line():
    conn = _FakeSocket([b"x" * 5000])
    _handle_client(conn, 1, MagicMock(), {}, AlertState(), StatusState())
    assert conn.closed
    assert conn.sent == [b"error: line too long\n"]


def test_handle_client_limits_commands_per_connection():
    conn = _FakeSocket([b"unknown x\n" * 65])
    _handle_client(conn, 1, MagicMock(), {}, AlertState(), StatusState())
    assert conn.closed
    assert len(conn.sent) == 65
    assert conn.sent[-1] == b"error: too many commands\n"


def test_handle_client_processes_lines_and_quit():
    conn = _FakeSocket([b"unknown x\nquit\n"])
    _handle_client(conn, 1, MagicMock(), {}, AlertState(), StatusState())
    assert conn.closed
    assert conn.sent == [b"error: unknown command 'unknown'\n", b"ok: goodbye\n"]


# ---------------------------------------------------------------------------
# Socket listener setup
# ---------------------------------------------------------------------------


def test_create_unix_socket_replaces_stale_file(tmp_path):
    import dcagent.agent as agent

    path = tmp_path / "dcagent.sock"
    path.write_text("stale")
    sock = agent._create_unix_socket(str(path))
    try:
        mode = os.stat(path).st_mode
        assert stat.S_ISSOCK(mode)
        assert stat.S_IMODE(mode) == 0o660
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.connect(str(path))
            conn, _ = sock.accept()
            conn.close()
        finally:
            client.close()
    finally:
        sock.close()
        os.remove(path)


def test_socket_listener_retries_setup_with_backoff(tmp_path, monkeypatch):
    import dcagent.agent as agent

    class _StopRetry(BaseException):
        pass

    attempts = []
    delays = []

    def _fail_create(path):
        attempts.append(path)
        raise OSError("bind failed")

    def _fake_sleep(delay):
        delays.append(delay)
        if len(delays) == 2:
            raise _StopRetry()

    monkeypatch.setattr(agent, "_create_unix_socket", _fail_create)
    monkeypatch.setattr(agent.time, "sleep", _fake_sleep)

    def _run():
        try:
            agent._socket_listener_unix(
                str(tmp_path / "dcagent.sock"),
                1,
                MagicMock(),
                {},
                AlertState(),
                StatusState(),
            )
        except _StopRetry:
            pass

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert len(attempts) == 2
    assert delays == [1.0, 2.0]


def test_socket_listener_runs_accept_loop_after_setup(tmp_path, monkeypatch, caplog):
    import dcagent.agent as agent

    class _StopAccept(BaseException):
        pass

    class _FakeListener:
        def __init__(self):
            self.closed = False

        def accept(self):
            raise _StopAccept()

        def close(self):
            self.closed = True

    fake = _FakeListener()
    monkeypatch.setattr(agent, "_create_unix_socket", lambda path: fake)

    path = str(tmp_path / "dcagent.sock")
    with caplog.at_level("INFO", logger="dcagent.agent"):
        with pytest.raises(_StopAccept):
            agent._socket_listener_unix(path, 1, MagicMock(), {}, AlertState(), StatusState())

    assert fake.closed
    assert "Socket listener started on %s (unix)" % path in caplog.text


# ---------------------------------------------------------------------------
# Heartbeat sender authentication and state bound
# ---------------------------------------------------------------------------


def _make_heartbeat_handler(state, sender_addr="real@example.com"):
    from dcagent.heartbeat import HeartbeatState

    assert isinstance(state, HeartbeatState)
    handler = state.make_handler()
    bot = MagicMock()
    bot.rpc.get_config.return_value = "7"
    bot.rpc.get_full_chat_by_id.return_value = SimpleNamespace(
        chat_type=ChatType.GROUP, self_in_group=True, can_send=True, contact_ids=[101]
    )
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


def test_heartbeat_next_seq_wraps():
    from dcagent.heartbeat import HeartbeatState

    state = HeartbeatState()
    assert state._next_seq() == 1
    state.seq = 999
    assert state._next_seq() == 0
    assert state._next_seq() == 1


def test_forward_alert_falls_back_to_first_admin_chat():
    from dcagent.heartbeat import HeartbeatState

    rpc = MagicMock()
    config = {"ui.admin_chats": "5,6", "ui.alert_chats": ""}
    rpc.get_config.side_effect = lambda accid, key: config.get(key, "")
    state = HeartbeatState()

    state._forward_alert("⚠️ Node offline: node@example.com", 1, rpc)

    assert rpc.send_msg.call_count == 1
    assert rpc.send_msg.call_args.args[1] == 5


# ---------------------------------------------------------------------------
# _print_invite_link
# ---------------------------------------------------------------------------


LINK = "https://i.delta.chat/#ABC"


def test_print_invite_link(capsys):
    _print_invite_link(LINK)
    out = capsys.readouterr().out
    assert LINK in out
    assert "█" in out
    assert "\x1b" not in out


def test_print_invite_link_fallback(monkeypatch, caplog):
    class FakeStdout:
        def __init__(self):
            self.encoding = "ascii"
            self.chunks = []

        def write(self, s):
            self.chunks.append(s)

        def flush(self):
            pass

    fake = FakeStdout()
    monkeypatch.setattr(sys, "stdout", fake)
    with caplog.at_level("WARNING"):
        _print_invite_link("https://i.delta.chat/#ABC")
    captured = "".join(fake.chunks)
    assert "https://i.delta.chat/#ABC" in captured
    assert "█" not in captured
    assert "QR code" in caplog.text


def test_print_invite_link_tty(monkeypatch):
    monkeypatch.setenv("DCAGENT_QR_BACKGROUND", "light")

    class FakeStdout:
        def __init__(self):
            self.chunks = []

        def write(self, s):
            self.chunks.append(s)

        def flush(self):
            pass

        def isatty(self):
            return True

    fake = FakeStdout()
    monkeypatch.setattr(sys, "stdout", fake)
    _print_invite_link("https://i.delta.chat/#ABC")
    captured = "".join(fake.chunks)
    assert "https://i.delta.chat/#ABC" in captured
    # link printed first
    assert captured.startswith("https://i.delta.chat/#ABC")
    assert "\x1b[47m" in captured
    assert "\x1b[30m" in captured
    # visible width check
    ansi_re = re.compile(r"\x1b\[[0-9;]*m")
    widths = [len(ansi_re.sub("", line)) for line in captured.splitlines()[1:]]
    assert widths and max(widths) <= 60
    assert max(widths) > 0


def test_print_invite_link_tty_dark(monkeypatch):
    monkeypatch.setenv("DCAGENT_QR_BACKGROUND", "dark")

    class FakeStdout:
        def __init__(self):
            self.chunks = []

        def write(self, s):
            self.chunks.append(s)

        def flush(self):
            pass

        def isatty(self):
            return True

    fake = FakeStdout()
    monkeypatch.setattr(sys, "stdout", fake)
    _print_invite_link("https://i.delta.chat/#ABC")
    captured = "".join(fake.chunks)
    assert "\x1b[40m" in captured
    assert "\x1b[37m" in captured
    ansi_re = re.compile(r"\x1b\[[0-9;]*m")
    widths = [len(ansi_re.sub("", line)) for line in captured.splitlines()[1:]]
    assert widths and max(widths) <= 60


def test_print_invite_link_tty_width_long(monkeypatch):
    monkeypatch.setenv("DCAGENT_QR_BACKGROUND", "light")

    class FakeStdout:
        def __init__(self):
            self.chunks = []

        def write(self, s):
            self.chunks.append(s)

        def flush(self):
            pass

        def isatty(self):
            return True

    fake = FakeStdout()
    monkeypatch.setattr(sys, "stdout", fake)
    long_link = LINK + "A" * 200
    _print_invite_link(long_link)
    captured = "".join(fake.chunks)
    assert long_link in captured
    assert "\x1b[47m" in captured
    assert "\x1b[30m" in captured
    ansi_re = re.compile(r"\x1b\[[0-9;]*m")
    widths = [len(ansi_re.sub("", line)) for line in captured.splitlines()[1:]]
    assert widths and max(widths) <= 60
    assert max(widths) > 0


def test_print_invite_link_encoding_none(monkeypatch):
    buf = io.StringIO()
    assert buf.isatty() is False
    monkeypatch.setattr(sys, "stdout", buf)
    _print_invite_link("https://i.delta.chat/#ABC")
    value = buf.getvalue()
    assert "https://i.delta.chat/#ABC" in value
    assert "█" in value


@pytest.mark.parametrize(
    "func,config_key",
    [
        (do_admin, "ui.admin_chats"),
        (do_alert, "ui.alert_chats"),
        (do_heartbeat, "ui.heartbeat_chats"),
    ],
)
def test_do_invite_prints_link_and_qr(func, config_key, monkeypatch, capsys):
    from argparse import Namespace

    _CHAT_LIST_CACHE.clear()
    rpc = MagicMock()
    rpc.get_all_account_ids.return_value = [42]
    rpc.is_configured.return_value = True

    def config_side(accid, key):
        if key == config_key:
            return "7"
        return ""

    rpc.get_config.side_effect = config_side
    rpc.get_chat_securejoin_qr_code.return_value = LINK

    func(rpc, Namespace(invite=None))

    rpc.get_chat_securejoin_qr_code.assert_called_once_with(42, 7)
    out = capsys.readouterr().out
    assert LINK in out
    assert "█" in out


# ---------------------------------------------------------------------------
# QR renderer polarity / geometry
# ---------------------------------------------------------------------------


def test_render_qr_tty_round_trip():
    import qrcode

    qr = qrcode.QRCode()
    qr.add_data(LINK)
    qr.make(fit=True)
    qr.border = 2
    matrix = qr.get_matrix()
    rows, cols = len(matrix), len(matrix[0])

    for dark in (True, False):
        text = _render_qr_tty(qr, dark)
        ansi_re = re.compile(r"\x1b\[[0-9;]*m")
        body_lines = [ansi_re.sub("", line) for line in text.splitlines()]
        while body_lines and body_lines[0] == "":
            body_lines.pop(0)
        while body_lines and body_lines[-1] == "":
            body_lines.pop()
        decoded = []
        for line in body_lines:
            row_top = []
            row_bottom = []
            for ch in line:
                if ch == "█":
                    row_top.append(1)
                    row_bottom.append(1)
                elif ch == "▀":
                    row_top.append(1)
                    row_bottom.append(0)
                elif ch == "▄":
                    row_top.append(0)
                    row_bottom.append(1)
                else:
                    row_top.append(0)
                    row_bottom.append(0)
            decoded.append((row_top, row_bottom))
        grid = []
        for top, bottom in decoded:
            grid.append(top)
            grid.append(bottom)
        if rows % 2:
            grid = grid[:rows]
        for r in range(len(grid)):
            while len(grid[r]) < cols:
                grid[r].append(0)
        assert len(grid) == rows
        for r in range(rows):
            assert len(grid[r]) == cols
            for c in range(cols):
                assert grid[r][c] == int(matrix[r][c]), (dark, r, c)


# ---------------------------------------------------------------------------
# _qr_inverted
# ---------------------------------------------------------------------------


def test_qr_inverted_env(monkeypatch, caplog):
    monkeypatch.delenv("DCAGENT_QR_BACKGROUND", raising=False)
    assert _qr_inverted() is False

    monkeypatch.setenv("DCAGENT_QR_BACKGROUND", "DARK")
    assert _qr_inverted() is True

    monkeypatch.setenv("DCAGENT_QR_BACKGROUND", " light ")
    assert _qr_inverted() is False

    monkeypatch.setenv("DCAGENT_QR_BACKGROUND", "bogus")
    with caplog.at_level("WARNING"):
        assert _qr_inverted() is False
    assert "DCAGENT_QR_BACKGROUND" in caplog.text


# ---------------------------------------------------------------------------
# Writable chat checks
# ---------------------------------------------------------------------------


def test_ensure_group_chat_true():
    rpc = MagicMock()
    rpc.get_full_chat_by_id.return_value = SimpleNamespace(
        chat_type=ChatType.GROUP, self_in_group=True, can_send=True, contact_ids=[1]
    )
    assert _ensure_group_chat(rpc, 42, 7) is None


def test_ensure_group_chat_false():
    rpc = MagicMock()
    rpc.get_full_chat_by_id.return_value = SimpleNamespace(
        chat_type=ChatType.SINGLE, self_in_group=True, can_send=True, contact_ids=[1]
    )
    with pytest.raises(AgentError, match="not a writable group"):
        _ensure_group_chat(rpc, 42, 7)


def test_ensure_group_chat_rpc_error():
    rpc = MagicMock()
    rpc.get_full_chat_by_id.side_effect = JsonRpcError({"code": -1, "message": "boom"})
    with pytest.raises(AgentError, match="not a writable group"):
        _ensure_group_chat(rpc, 42, 7)


def test_ensure_group_chat_eventually_retries(monkeypatch):
    from dcagent.bot import _ensure_group_chat_eventually

    monkeypatch.setattr("dcagent.bot.time.sleep", lambda _delay: None)
    calls = []

    def fake_ensure(rpc, accid, chat_id):
        calls.append(chat_id)
        if len(calls) == 1:
            raise AgentError("not a writable group")

    monkeypatch.setattr("dcagent.bot._ensure_group_chat", fake_ensure)
    _ensure_group_chat_eventually(MagicMock(), 42, 7)
    assert calls == [7, 7]


def test_ensure_group_chat_eventually_exhausts_attempts(monkeypatch):
    from dcagent import bot

    monkeypatch.setattr(bot.time, "sleep", lambda _delay: None)
    calls = []

    def fake_ensure(rpc, accid, chat_id):
        calls.append(chat_id)
        raise AgentError("not a writable group")

    monkeypatch.setattr(bot, "_ensure_group_chat", fake_ensure)
    with pytest.raises(AgentError, match="not a writable group"):
        bot._ensure_group_chat_eventually(MagicMock(), 42, 7)
    assert len(calls) == bot._GROUP_CHAT_RETRY_ATTEMPTS


def test_securejoin_retries_writable_check(monkeypatch):
    from dcagent import bot

    monkeypatch.setattr(bot.time, "sleep", lambda _delay: None)
    rpc = MagicMock()
    rpc.secure_join.return_value = 12
    rpc.get_next_event.return_value = SimpleNamespace(
        event={"kind": EventType.SECUREJOIN_JOINER_PROGRESS, "progress": 1000}
    )
    calls = []

    def fake_ensure(rpc, accid, chat_id):
        calls.append(chat_id)
        if len(calls) == 1:
            raise AgentError("not a writable group")

    monkeypatch.setattr(bot, "_ensure_group_chat", fake_ensure)
    assert bot._securejoin(rpc, 42, "https://i.delta.chat/#ABC") == 12
    assert calls == [12, 12]


@pytest.mark.parametrize(
    "func,config_key",
    [
        (do_admin, "ui.admin_chats"),
        (do_alert, "ui.alert_chats"),
        (do_heartbeat, "ui.heartbeat_chats"),
    ],
)
def test_do_join_rejects_nonwritable_group(func, config_key, monkeypatch):
    from argparse import Namespace

    _CHAT_LIST_CACHE.clear()
    rpc = MagicMock()
    rpc.get_all_account_ids.return_value = [42]
    rpc.is_configured.return_value = True
    rpc.get_full_chat_by_id.return_value = SimpleNamespace(
        chat_type=ChatType.IN_BROADCAST, self_in_group=False, can_send=False, contact_ids=[]
    )

    def _fake_securejoin(rpc, accid, invite):
        from dcagent.bot import _ensure_group_chat

        _ensure_group_chat(rpc, accid, 12)
        return 12

    monkeypatch.setattr("dcagent.bot._securejoin", _fake_securejoin)

    with pytest.raises(AgentError):
        func(rpc, Namespace(invite="https://i.delta.chat/#ABC"))
    rpc.set_config.assert_not_called()


def test_reply_graceful():
    bot = MagicMock()
    bot.rpc.send_msg.side_effect = RuntimeError("boom")
    # must not raise
    _reply(bot, 1, 2, "hi")
    bot.rpc.send_msg.assert_called_once()


# ---------------------------------------------------------------------------
# Async SecureJoin
# ---------------------------------------------------------------------------


@pytest.fixture
def securejoin_module():
    from dcagent import bot

    bot._drain_securejoin_progress()
    if bot._SECUREJOIN_BUSY.locked():
        bot._SECUREJOIN_BUSY.release()
    yield bot
    bot._drain_securejoin_progress()
    if bot._SECUREJOIN_BUSY.locked():
        bot._SECUREJOIN_BUSY.release()


def _feed_securejoin_progress(module, progress):
    module._on_securejoin_progress(
        None,
        1,
        SimpleNamespace(kind=EventType.SECUREJOIN_JOINER_PROGRESS, progress=progress),
    )


def _wait_lock_released(lock, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not lock.acquire(blocking=False):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.005)
    lock.release()
    return True


def test_securejoin_async_success(securejoin_module, monkeypatch):
    monkeypatch.setattr(securejoin_module, "_JOIN_TIMEOUT", 2.0)
    rpc = MagicMock()
    rpc.secure_join.return_value = 12
    done = threading.Event()
    result = {}

    def on_done(chat_id, error):
        result["chat_id"] = chat_id
        result["error"] = error
        done.set()

    chat_id = securejoin_module._securejoin_async(rpc, 42, "https://i.delta.chat/#ABC", on_done)
    assert chat_id == 12
    rpc.start_io.assert_called_once_with(42)
    rpc.secure_join.assert_called_once_with(42, "https://i.delta.chat/#ABC")

    _feed_securejoin_progress(securejoin_module, 1000)
    assert done.wait(2.0)
    assert result == {"chat_id": 12, "error": None}


def test_securejoin_async_failure(securejoin_module, monkeypatch):
    monkeypatch.setattr(securejoin_module, "_JOIN_TIMEOUT", 2.0)
    rpc = MagicMock()
    rpc.secure_join.return_value = 12
    done = threading.Event()
    result = {}

    def on_done(chat_id, error):
        result["chat_id"] = chat_id
        result["error"] = error
        done.set()

    securejoin_module._securejoin_async(rpc, 42, "https://i.delta.chat/#ABC", on_done)
    _feed_securejoin_progress(securejoin_module, 0)
    assert done.wait(2.0)
    assert result["chat_id"] is None
    assert isinstance(result["error"], AgentError)
    assert "failed" in str(result["error"]).lower()


def test_securejoin_async_timeout(securejoin_module, monkeypatch):
    monkeypatch.setattr(securejoin_module, "_JOIN_TIMEOUT", 0.05)
    rpc = MagicMock()
    rpc.secure_join.return_value = 12
    done = threading.Event()
    result = {}

    def on_done(chat_id, error):
        result["chat_id"] = chat_id
        result["error"] = error
        done.set()

    securejoin_module._securejoin_async(rpc, 42, "https://i.delta.chat/#ABC", on_done)
    assert done.wait(2.0)
    assert result["chat_id"] is None
    assert isinstance(result["error"], AgentError)
    assert "timed out" in str(result["error"]).lower()


def test_securejoin_async_rejects_concurrent(securejoin_module):
    assert securejoin_module._SECUREJOIN_BUSY.acquire(blocking=False)
    rpc = MagicMock()
    with pytest.raises(AgentError, match="already in progress"):
        securejoin_module._securejoin_async(rpc, 42, "https://i.delta.chat/#ABC", lambda c, e: None)
    rpc.start_io.assert_not_called()
    rpc.secure_join.assert_not_called()


def test_on_securejoin_progress_forwards_progress(securejoin_module):
    securejoin_module._on_securejoin_progress(None, 1, SimpleNamespace(kind=EventType.INFO, progress=500))
    with pytest.raises(queue.Empty):
        securejoin_module._SECUREJOIN_PROGRESS.get_nowait()
    _feed_securejoin_progress(securejoin_module, 1000)
    assert securejoin_module._SECUREJOIN_PROGRESS.get_nowait() == 1000


@pytest.mark.parametrize("progress", [1000, 0, None], ids=["success", "failure", "timeout"])
def test_securejoin_async_releases_lock(securejoin_module, monkeypatch, progress):
    if progress is None:
        monkeypatch.setattr(securejoin_module, "_JOIN_TIMEOUT", 0.05)
    else:
        monkeypatch.setattr(securejoin_module, "_JOIN_TIMEOUT", 2.0)
    rpc = MagicMock()
    rpc.secure_join.return_value = 12
    done = threading.Event()
    securejoin_module._securejoin_async(rpc, 42, "https://i.delta.chat/#ABC", lambda chat_id, error: done.set())
    if progress is not None:
        _feed_securejoin_progress(securejoin_module, progress)
    assert done.wait(2.0)
    assert _wait_lock_released(securejoin_module._SECUREJOIN_BUSY)


@pytest.mark.parametrize(
    "handler_name,command,kind,add_name",
    [
        ("_on_alert", "/alert", "alert", "_add_alert_chat"),
        ("_on_admin", "/admin", "admin", "_add_admin_chat"),
        ("_on_heartbeat", "/heartbeat", "heartbeat", "_add_heartbeat_chat"),
    ],
)
def test_join_command_uses_async_securejoin(securejoin_module, monkeypatch, handler_name, command, kind, add_name):
    import dcagent.agent as agent

    monkeypatch.setattr("dcagent.bot._is_authorized_admin", lambda rpc, accid, chat_id, from_id: True)
    captured = {}

    def fake_async(rpc, accid, invite, on_done):
        captured["invite"] = invite
        captured["on_done"] = on_done
        return 12

    monkeypatch.setattr(securejoin_module, "_securejoin_async", fake_async)
    monkeypatch.setattr(securejoin_module, "_ensure_group_chat", lambda rpc, accid, chat_id: None)
    added = []
    monkeypatch.setattr(securejoin_module, add_name, lambda rpc, accid, chat_id: added.append(chat_id))
    bot = MagicMock()
    event = MagicMock()
    event.msg.chat_id = 5
    event.msg.from_id = 10
    event.msg.text = f"{command} https://i.delta.chat/#ABC"

    getattr(agent, handler_name)(bot, accid=1, event=event)

    assert captured["invite"] == "https://i.delta.chat/#ABC"
    bot.rpc.get_next_event.assert_not_called()
    replies = [c.args[2].text for c in bot.rpc.send_msg.call_args_list]
    assert replies == [f"⏳ Joining {kind} chat…"]

    captured["on_done"](12, None)
    assert added == [12]
    replies = [c.args[2].text for c in bot.rpc.send_msg.call_args_list]
    assert replies[-1] == f"✓ Joined {kind} chat (chat_id=12)"

    captured["on_done"](None, AgentError("boom"))
    replies = [c.args[2].text for c in bot.rpc.send_msg.call_args_list]
    assert replies[-1] == "❌ Error: boom"


# ---------------------------------------------------------------------------
# Admin roster
# ---------------------------------------------------------------------------


def test_parse_admin_contacts_skips_malformed_and_specials():
    from dcagent import bot

    raw = f"10, abc, {SpecialContactId.LAST_SPECIAL}, 11"
    assert bot._parse_admin_contacts(raw) == {10, 11}
    assert bot._parse_admin_contacts(None) == set()


def test_refresh_admin_roster_enrollment(monkeypatch):
    from dcagent import bot

    monkeypatch.setattr(bot, "_get_admin_chats", lambda rpc, accid: [7])
    full = SimpleNamespace(chat_type=ChatType.GROUP, self_in_group=True, can_send=True, contact_ids=[10, 11])
    rpc = MagicMock()
    rpc.get_full_chat_by_id.return_value = full
    rpc.get_config.return_value = ""
    bot._ADMIN_ROSTER_CACHE.pop(42, None)
    addrs = bot._refresh_admin_roster(rpc, 42, force=True)
    assert addrs == {10, 11}
    rpc.set_config.assert_called_with(42, "ui.admin_contacts", "10,11")


def test_refresh_admin_roster_removal(monkeypatch):
    from dcagent import bot

    monkeypatch.setattr(bot, "_get_admin_chats", lambda rpc, accid: [7])
    full = SimpleNamespace(chat_type=ChatType.GROUP, self_in_group=True, can_send=True, contact_ids=[10])
    rpc = MagicMock()
    rpc.get_full_chat_by_id.return_value = full
    rpc.get_config.return_value = "10,11"
    bot._ADMIN_ROSTER_CACHE.pop(42, None)
    contacts = bot._refresh_admin_roster(rpc, 42, force=True)
    assert contacts == {10}
    assert 11 not in contacts


def test_refresh_admin_roster_migration(monkeypatch):
    from dcagent import bot

    monkeypatch.setattr(bot, "_get_admin_chats", lambda rpc, accid: [7])
    full = SimpleNamespace(chat_type=ChatType.GROUP, self_in_group=True, can_send=True, contact_ids=[10])
    rpc = MagicMock()
    rpc.get_full_chat_by_id.return_value = full

    def get_config(accid, key):
        if key == "ui.admin_chats":
            return "7"
        return ""

    rpc.get_config.side_effect = get_config
    bot._ADMIN_ROSTER_CACHE.pop(42, None)
    contacts = bot._refresh_admin_roster(rpc, 42, force=True)
    assert contacts == {10}


def test_is_admin_sender_special_and_member(monkeypatch):
    from dcagent import bot

    monkeypatch.setattr(bot, "_get_admin_roster", lambda rpc, accid: {10})
    rpc = MagicMock()
    assert bot._is_admin_sender(rpc, 42, 10) is True
    assert bot._is_admin_sender(rpc, 42, 9) is False
    assert bot._is_admin_sender(rpc, 42, 5) is False
    assert bot._is_admin_sender(rpc, 42, "x") is False
    assert bot._is_admin_sender(rpc, 42, 11) is False


def test_is_admin_sender_rpc_failure_fallback(monkeypatch):
    from dcagent import bot

    monkeypatch.setattr(bot, "_get_admin_roster", lambda rpc, accid: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(bot, "_stored_admin_contacts", lambda rpc, accid: {10})
    rpc = MagicMock()
    assert bot._is_admin_sender(rpc, 42, 10) is True


def test_command_handler_admin_sender(monkeypatch):
    from dcagent.agent import _on_ping

    monkeypatch.setattr("dcagent.bot._is_authorized_admin", lambda rpc, accid, chat_id, from_id: False)
    bot = MagicMock()
    event = MagicMock()
    event.msg.chat_id = 5
    event.msg.from_id = 10
    _on_ping(bot, accid=1, event=event)
    bot.rpc.send_msg.assert_called_once()
    assert "Only admins" in bot.rpc.send_msg.call_args[0][2].text

    monkeypatch.setattr("dcagent.bot._is_authorized_admin", lambda rpc, accid, chat_id, from_id: True)
    bot2 = MagicMock()
    event2 = MagicMock()
    event2.msg.chat_id = 5
    event2.msg.from_id = 10
    _on_ping(bot2, accid=1, event=event2)
    bot2.rpc.send_msg.assert_called_once()


def test_heartbeat_ignores_non_member():
    from dcagent.heartbeat import HeartbeatState

    state = HeartbeatState()
    handler, bot, event = _make_heartbeat_handler(state)
    # make from_id not in group members
    bot.rpc.get_full_chat_by_id.return_value = SimpleNamespace(
        chat_type=ChatType.GROUP, self_in_group=True, can_send=True, contact_ids=[999]
    )
    bot.rpc.get_contact.return_value = SimpleNamespace(address="real@example.com")
    handler(bot, 1, event)
    bot.rpc.get_contact.assert_not_called()
    assert state.last_seen == {}


@pytest.fixture(autouse=True)
def _clear_admin_roster_cache():
    from dcagent import bot

    bot._ADMIN_ROSTER_CACHE.clear()
    yield
    bot._ADMIN_ROSTER_CACHE.clear()


def test_is_admin_sender_contact_id_collision(monkeypatch):
    from dcagent import bot

    monkeypatch.setattr(bot, "_get_admin_roster", lambda rpc, accid: {10})
    rpc = MagicMock()
    assert bot._is_admin_sender(rpc, 42, 10) is True
    assert bot._is_admin_sender(rpc, 42, 11) is False


def test_refresh_admin_roster_error_aborts(monkeypatch):
    from dcagent import bot

    monkeypatch.setattr(bot, "_get_admin_chats", lambda rpc, accid: [7])
    # first chat read error
    rpc = MagicMock()
    rpc.get_full_chat_by_id.side_effect = JsonRpcError({"code": -1, "message": "boom"})
    rpc.get_config.return_value = "10"
    bot._ADMIN_ROSTER_CACHE.pop(42, None)
    bot._ADMIN_ROSTER_CACHE[42] = (time.monotonic(), frozenset({10}))
    result = bot._refresh_admin_roster(rpc, 42, force=True)
    # last known roster returned
    assert result == {10}
    # persisted not overwritten (set_config not called)
    rpc.set_config.assert_not_called()


def test_refresh_admin_roster_invalid_drops_members(monkeypatch):
    from dcagent import bot

    monkeypatch.setattr(bot, "_get_admin_chats", lambda rpc, accid: [7])
    rpc = MagicMock()
    rpc.get_full_chat_by_id.return_value = SimpleNamespace(
        chat_type=ChatType.SINGLE, self_in_group=True, can_send=True, contact_ids=[10]
    )
    rpc.get_config.return_value = "10"
    bot._ADMIN_ROSTER_CACHE.pop(42, None)
    result = bot._refresh_admin_roster(rpc, 42, force=True)
    assert result == set()
    rpc.set_config.assert_called()


def test_authorized_admin_origin_chat(monkeypatch):
    from dcagent import bot

    monkeypatch.setattr(bot, "_get_admin_chats", lambda rpc, accid: [5])
    monkeypatch.setattr(bot, "_is_admin_sender", lambda rpc, accid, from_id: True)
    monkeypatch.setattr(bot, "_get_admin_chats", lambda rpc, accid: [5])
    rpc = MagicMock()
    assert bot._is_authorized_admin(rpc, 42, 5, 10) is True
    assert bot._is_authorized_admin(rpc, 42, 99, 10) is False
    monkeypatch.setattr(bot, "_is_admin_sender", lambda rpc, accid, from_id: False)
    assert bot._is_authorized_admin(rpc, 42, 5, 10) is False


def test_on_chats_origin_and_roster(monkeypatch):
    from dcagent.agent import _on_chats

    monkeypatch.setattr("dcagent.bot._is_authorized_admin", lambda rpc, accid, chat_id, from_id: True)
    monkeypatch.setattr("dcagent.bot._refresh_admin_roster", lambda rpc, accid, force=False: {10})
    monkeypatch.setattr("dcagent.bot._get_admin_roster", lambda rpc, accid: {10})
    monkeypatch.setattr("dcagent.bot._get_admin_chats", lambda rpc, accid: [7])
    monkeypatch.setattr("dcagent.bot._get_alert_chats", lambda rpc, accid: [])
    monkeypatch.setattr("dcagent.bot._get_heartbeat_chats", lambda rpc, accid: [])
    monkeypatch.setattr("dcagent.bot._group_member_state", lambda rpc, accid, cid: ("writable", [10]))
    bot = MagicMock()
    bot.rpc.get_full_chat_by_id.return_value = SimpleNamespace(name="Admin Group")
    bot.rpc.get_contact.return_value = SimpleNamespace(address="a@example.com", display_name="Alice", name="Alice")
    event = MagicMock()
    event.msg.chat_id = 5
    event.msg.from_id = 10
    _on_chats(bot, accid=1, event=event)
    text = bot.rpc.send_msg.call_args[0][2].text
    assert "Admin Group" in text
    assert "chat_id=7" in text
    assert "Alice <a@example.com>" in text


def test_on_leave_removes_and_refreshes(monkeypatch):
    from dcagent.agent import _on_leave

    monkeypatch.setattr("dcagent.bot._is_authorized_admin", lambda rpc, accid, chat_id, from_id: True)
    bot = MagicMock()
    monkeypatch.setattr("dcagent.bot._get_admin_chats", lambda rpc, accid: [7])
    monkeypatch.setattr("dcagent.bot._get_alert_chats", lambda rpc, accid: [7])
    monkeypatch.setattr("dcagent.bot._get_heartbeat_chats", lambda rpc, accid: [7])
    monkeypatch.setattr("dcagent.bot._invalidate_chat_cache", lambda accid, key=None: None)
    monkeypatch.setattr("dcagent.bot._invalidate_admin_roster", lambda accid: None)
    monkeypatch.setattr("dcagent.bot._refresh_admin_roster", lambda rpc, accid, force=False: set())
    event = MagicMock()
    event.msg.chat_id = 5
    event.msg.from_id = 10
    event.msg.text = "/leave 7"
    _on_leave(bot, accid=1, event=event)
    calls = [c.args for c in bot.rpc.set_config.call_args_list]
    assert any("ui.heartbeat_chats" in str(c) for c in calls)
    remove_calls = bot.rpc.remove_contact_from_chat.call_args_list
    assert len(remove_calls) == 1
    assert remove_calls[0].args[:2] == (1, 7)
    assert remove_calls[0].args[2] is SpecialContactId.SELF


def test_roster_ttl_expiry(monkeypatch):
    from dcagent import bot

    bot._ADMIN_ROSTER_CACHE.clear()
    monkeypatch.setattr(bot, "_get_admin_chats", lambda rpc, accid: [7])
    rpc = MagicMock()
    rpc.get_full_chat_by_id.return_value = SimpleNamespace(
        chat_type=ChatType.GROUP, self_in_group=True, can_send=True, contact_ids=[10]
    )
    rpc.get_config.return_value = ""

    bot._refresh_admin_roster(rpc, 42, force=True)
    assert rpc.get_full_chat_by_id.call_count == 1

    # within TTL, non-force uses cache
    bot._refresh_admin_roster(rpc, 42, force=False)
    assert rpc.get_full_chat_by_id.call_count == 1

    # invalidate then refresh -> second call
    bot._invalidate_admin_roster(42)
    bot._refresh_admin_roster(rpc, 42, force=False)
    assert rpc.get_full_chat_by_id.call_count == 2


def test_admin_roster_change_clears_cache(monkeypatch):
    from dcagent import bot
    from dcagent.agent import _on_admin_roster_change

    bot._ADMIN_ROSTER_CACHE[42] = (time.monotonic(), frozenset({10}))
    _on_admin_roster_change(MagicMock(), 42, MagicMock())
    assert 42 not in bot._ADMIN_ROSTER_CACHE


# ---------------------------------------------------------------------------
# Account lock
# ---------------------------------------------------------------------------


def _unused_pid() -> int:
    for pid in range(4_000_000, 4_000_100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return pid
        except PermissionError:
            continue
    raise AssertionError("no unused PID found")


def test_acquire_lock_concurrent(tmp_path):
    from dcagent import bot

    lock_file = bot._get_dcagent_lock_file(str(tmp_path))
    os.makedirs(os.path.dirname(lock_file), exist_ok=True)
    barrier = threading.Barrier(2)
    results: list[str | None] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait()
            results.append(bot._acquire_dcagent_lock(str(tmp_path)))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert results.count(None) == 1
    assert results.count(lock_file) == 1


def test_acquire_lock_recovers_stale(tmp_path):
    from dcagent import bot

    lock_file = bot._get_dcagent_lock_file(str(tmp_path))
    os.makedirs(os.path.dirname(lock_file), exist_ok=True)
    with open(lock_file, "w") as f:
        f.write(str(_unused_pid()))

    assert bot._acquire_dcagent_lock(str(tmp_path)) is None
    with open(lock_file) as f:
        assert int(f.read().strip()) == os.getpid()


def test_acquire_lock_live_holder(tmp_path):
    from dcagent import bot

    lock_file = bot._get_dcagent_lock_file(str(tmp_path))
    os.makedirs(os.path.dirname(lock_file), exist_ok=True)
    original = f" {os.getpid()} \n"
    with open(lock_file, "w") as f:
        f.write(original)

    assert bot._acquire_dcagent_lock(str(tmp_path)) == lock_file
    with open(lock_file) as f:
        assert f.read() == original


def test_acquire_lock_recovers_corrupt(tmp_path):
    from dcagent import bot

    lock_file = bot._get_dcagent_lock_file(str(tmp_path))
    os.makedirs(os.path.dirname(lock_file), exist_ok=True)
    with open(lock_file, "w") as f:
        f.write("not-a-pid")

    assert bot._acquire_dcagent_lock(str(tmp_path)) is None
    with open(lock_file) as f:
        assert int(f.read().strip()) == os.getpid()


def test_lock_file_outside_core_accounts_dir(tmp_path):
    from dcagent import bot

    accounts_dir = bot._accounts_dir(str(tmp_path))
    lock_file = bot._get_dcagent_lock_file(str(tmp_path))

    assert lock_file == str(tmp_path / ".dcagent.lock")
    assert os.path.commonpath([lock_file, accounts_dir]) != accounts_dir
    assert not os.path.exists(accounts_dir)


def test_acquire_lock_does_not_create_accounts_dir(tmp_path):
    from dcagent import bot

    assert bot._acquire_dcagent_lock(str(tmp_path)) is None
    assert os.path.exists(tmp_path / ".dcagent.lock")
    assert not os.path.exists(tmp_path / "accounts")


# ---------------------------------------------------------------------------
# Import-time signal registration
# ---------------------------------------------------------------------------


def test_import_bot_off_main_thread():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = (
        "import threading\n"
        "errors = []\n"
        "def _run():\n"
        "    try:\n"
        "        import dcagent.bot\n"
        "    except BaseException as exc:\n"
        "        errors.append(repr(exc))\n"
        "t = threading.Thread(target=_run)\n"
        "t.start()\n"
        "t.join()\n"
        "assert not errors, errors\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_main_registers_sigterm_handler(monkeypatch):
    import dcagent.bot as bot

    registered = []
    monkeypatch.setattr(bot.signal, "signal", lambda sig, handler: registered.append((sig, handler)))
    with pytest.raises(SystemExit):
        bot.main([])
    assert registered == [(bot.signal.SIGTERM, bot._sigterm_handler)]
