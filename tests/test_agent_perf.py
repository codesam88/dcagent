"""Tests for internal caching and deduplication optimizations."""

from unittest.mock import MagicMock

import dcagent.agent as agent
from dcagent.agent import StatusState
from dcagent.bot import _add_admin_chat, _get_admin_chats, _invalidate_chat_cache


def _reset_state() -> None:
    _invalidate_chat_cache(1)
    agent._last_selfstatus.pop(1, None)


def setup_function():
    _reset_state()


def teardown_function():
    _reset_state()


def test_get_admin_chats_cached():
    rpc = MagicMock()
    rpc.get_config.return_value = "5,7"
    assert _get_admin_chats(rpc, 1) == [5, 7]
    assert _get_admin_chats(rpc, 1) == [5, 7]
    rpc.get_config.assert_called_once_with(1, "ui.admin_chats")


def test_get_admin_chats_returns_copy():
    rpc = MagicMock()
    rpc.get_config.return_value = "5"
    chats = _get_admin_chats(rpc, 1)
    chats.append(9)
    assert _get_admin_chats(rpc, 1) == [5]


def test_add_admin_chat_invalidates_cache():
    rpc = MagicMock()
    rpc.get_config.return_value = "5"
    _add_admin_chat(rpc, 1, 7)
    rpc.set_config.assert_called_once_with(1, "ui.admin_chats", "5,7")
    # The cache was invalidated, so the new value is read from the config.
    rpc.get_config.return_value = "5,7"
    assert _get_admin_chats(rpc, 1) == [5, 7]


def test_pipe_do_status_skips_unchanged():
    rpc = MagicMock()
    status_map = {}
    status_state = StatusState(dedup=0.0)
    agent._socket_do_status("cpu 45%", 1, rpc, status_map, status_state)
    agent._socket_do_status("cpu 45%", 1, rpc, status_map, status_state)
    rpc.set_config.assert_called_once_with(1, "selfstatus", "45%")


def test_pipe_do_status_writes_on_change():
    rpc = MagicMock()
    status_map = {}
    status_state = StatusState(dedup=0.0)
    agent._socket_do_status("cpu 45%", 1, rpc, status_map, status_state)
    agent._socket_do_status("cpu 50%", 1, rpc, status_map, status_state)
    assert rpc.set_config.call_count == 2
