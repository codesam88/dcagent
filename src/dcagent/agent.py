"""
dcagent agent — chat handlers, socket listener, and full run_bot() implementation.

Importing this module patches dcagent.bot.run_bot with the full implementation
(message handlers + socket listener). The entry point is main() which does that
patch then delegates to bot.main().

To use dcagent without the agent layer (bare event loop), run bot.main() directly.
"""

import logging
import os
import re
import socket
import stat
import struct
import threading
import time
from collections import deque
from datetime import datetime

from deltachat2 import Bot, EventType, MsgData, Rpc, SpecialContactId, events

import dcagent.bot as _bot
import dcagent.heartbeat as _heartbeat
from dcagent.bot import APP_NAME, AgentError, get_addrs

log = logging.getLogger(__name__)

# Module-level flag for test mode (set by run_bot)
_testmode = False

# Last selfstatus value written per account, to skip redundant config writes.
_last_selfstatus: dict[int, str] = {}

# Socket listener limits
_MAX_CONCURRENT_CONNECTIONS = 16
_MAX_LINE_BYTES = 4096
_MAX_COMMANDS_PER_CONNECTION = 64
_SOCKET_LISTENER_BACKOFF = 1.0
_SOCKET_LISTENER_BACKOFF_MAX = 5.0


def _env_int(name, default):
    try:
        return int(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default


def _env_float(name, default):
    try:
        return float(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default


_DURATION_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_DURATION_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([smhd])")
_DURATION_PLAIN_RE = re.compile(r"\d+(?:\.\d+)?")


def parse_duration(value):
    """Parse a duration such as '30s', '5m', '1h', '1h30m' or plain seconds.

    Returns the duration in seconds, or None when the value is invalid or
    negative.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if value >= 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if not text:
        return None
    if _DURATION_PLAIN_RE.fullmatch(text):
        return float(text)
    total = 0.0
    pos = 0
    while pos < len(text):
        match = _DURATION_TOKEN_RE.match(text, pos)
        if not match:
            return None
        total += float(match.group(1)) * _DURATION_UNITS[match.group(2)]
        pos = match.end()
    return total


def format_duration(seconds):
    """Render seconds without a trailing '.0' for whole values."""
    seconds = float(seconds)
    return str(int(seconds)) if seconds.is_integer() else repr(seconds)


def _env_duration(name, default):
    raw = os.environ.get(name)
    if raw is None:
        return default
    text = raw.strip().lower()
    if text in ("", "inf", "infinity", "never", "none", "off"):
        return float("inf")
    seconds = parse_duration(raw)
    return default if seconds is None else seconds


# Alert handling defaults (see README "Handling of Alert Inputs").
# ALERT_DEDUP is the per-category repeat interval in seconds. The default is
# infinity: identical repeats stay suppressed until the message changes, which
# is the historical behaviour. 0 disables the repeat throttle.
ALERT_DEDUP = _env_duration("DCAGENT_ALERT_DEDUP", float("inf"))
ALERT_MAX_PER_MINUTE = _env_int("DCAGENT_ALERT_MAX_PER_MINUTE", 20)
ALERT_MAX_PER_HOUR = _env_int("DCAGENT_ALERT_MAX_PER_HOUR", 120)
# Minimum interval between status updates for the same key.
STATUS_DEDUP = _env_float("DCAGENT_STATUS_DEDUP", 60.0)


class AlertState:
    """Per-category alert memory plus global send rate limits.

    `messages` remembers the last message per category so identical repeats can
    be suppressed and recoveries can report the previous text. `sent_at` records
    when a category last actually sent, and `history` feeds the global caps.
    """

    def __init__(self, dedup=None, max_per_minute=None, max_per_hour=None):
        self.dedup = ALERT_DEDUP if dedup is None else dedup
        self.max_per_minute = ALERT_MAX_PER_MINUTE if max_per_minute is None else max_per_minute
        self.max_per_hour = ALERT_MAX_PER_HOUR if max_per_hour is None else max_per_hour
        self.messages: dict[str, str] = {}
        self.sent_at: dict[str, float] = {}
        self.history: deque[float] = deque()

    def evaluate(self, category, message, dedup, now):
        """Decide whether to send an alert.

        Returns (text, reason, new_message): `text` is None when suppressed and
        `reason` explains why; `new_message` is the message to remember for the
        category.
        """
        previous = self.messages.get(category, "")
        if message == "" and previous != "":
            text = f"{category}: recovered (was: {previous})"
        elif message == "":
            return None, "no state change", message
        elif message != previous:
            text = f"{category}: {message}"
        elif dedup <= 0:
            # Repeat throttle disabled: send identical repeats.
            text = f"{category}: {message}"
        else:
            last_sent = self.sent_at.get(category)
            if last_sent is not None and now - last_sent < dedup:
                return None, "deduplicated", message
            text = f"{category}: {message}"

        if not self._within_limits(now):
            return None, "global rate limit", message
        return text, None, message

    def commit(self, category, message, now, sent):
        """Remember a message; when sent, record the send time and history."""
        self.messages[category] = message
        if sent:
            self.sent_at[category] = now
            self._prune_history(now)
            self.history.append(now)

    def _within_limits(self, now):
        self._prune_history(now)
        if self.max_per_minute and sum(1 for t in self.history if now - t <= 60.0) >= self.max_per_minute:
            return False
        if self.max_per_hour and len(self.history) >= self.max_per_hour:
            return False
        return True

    def _prune_history(self, now):
        cutoff = now - 3600.0
        while self.history and self.history[0] < cutoff:
            self.history.popleft()


class StatusState:
    """Per-key minimum interval between status updates."""

    def __init__(self, dedup=None):
        self.dedup = STATUS_DEDUP if dedup is None else dedup
        self.sent_at: dict[str, float] = {}

    def allow(self, key, now):
        if self.dedup <= 0:
            return True
        last = self.sent_at.get(key)
        if last is None:
            return True
        return now - last >= self.dedup

    def record(self, key, now):
        self.sent_at[key] = now


# ---------------------------------------------------------------------------
# Socket listener
# ---------------------------------------------------------------------------


def _ensure_unix_socket(path: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if os.path.exists(path):
        if not stat.S_ISSOCK(os.stat(path).st_mode):
            log.warning("%s exists but is not a socket — removing it", path)
        else:
            log.debug("Removing stale socket %s", path)
        os.remove(path)


def _create_unix_socket(path: str) -> socket.socket:
    """Create and start a listening Unix domain socket at path."""
    _ensure_unix_socket(path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(path)
        # Owner and group (the bot's primary group, i.e. dcagent in the packaged
        # service) may read/write; others have no access.
        os.chmod(path, 0o660)
        sock.listen(5)
    except OSError:
        sock.close()
        raise
    return sock


def _peer_credentials(conn: socket.socket) -> tuple[int, int, int] | None:
    """Return (pid, uid, gid) of a Unix socket peer via SO_PEERCRED, or None."""
    if not hasattr(socket, "SO_PEERCRED"):
        return None
    try:
        raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", raw)
    except (OSError, struct.error) as exc:
        log.debug("Could not read peer credentials: %s", exc)
        return None


def _peer_in_group(uid: int, gid: int) -> bool:
    """Return True if the peer's user is in the bot's primary group.

    The peer's primary gid comes from SO_PEERCRED; supplementary groups are
    resolved from the user database so membership via either the primary or a
    supplementary group works. Fails closed if the user cannot be resolved.
    """
    own_gid = os.getgid()
    if gid == own_gid:
        return True
    try:
        import pwd

        user = pwd.getpwuid(uid).pw_name
        groups = os.getgrouplist(user, gid)
    except (ImportError, KeyError, OSError, AttributeError):
        return False
    return own_gid in groups


def _peer_allowed(conn: socket.socket, expected_uid: int | None = None) -> bool:
    """Return True if the peer is root, the bot user, or in the bot's group."""
    if not hasattr(socket, "SO_PEERCRED"):
        # No SO_PEERCRED on this platform; access is restricted by socket mode.
        return True
    creds = _peer_credentials(conn)
    if creds is None:
        return False
    _pid, uid, gid = creds
    if uid == 0:
        return True
    if uid == (expected_uid if expected_uid is not None else os.getuid()):
        return True
    return _peer_in_group(uid, gid)


def _parse_alert_args(args: str) -> tuple[str, str, float | None, str | None]:
    """Parse `alert [--dedup=DURATION] <category> [message]`.

    Returns (category, message, dedup, error). `dedup` is None when the option
    is absent (the configured default applies) and 0 disables the repeat
    throttle.
    """
    tokens = args.split()
    dedup = None
    while tokens and tokens[0].startswith("--"):
        token = tokens.pop(0)
        if token == "--dedup":
            dedup = 0.0
        elif token.startswith("--dedup="):
            raw = token.split("=", 1)[1]
            seconds = parse_duration(raw)
            if seconds is None:
                return "", "", None, f"error: invalid dedup duration {raw!r}"
            dedup = seconds
        else:
            return "", "", None, f"error: unknown alert option {token!r}"
    if not tokens:
        return "", "", None, "error: alert command requires category"
    category = tokens[0]
    message = " ".join(tokens[1:])
    return category, message, dedup, None


def _socket_do_alert(args: str, accid: int, rpc: Rpc, alerts: AlertState) -> str:
    """Handle alert command: parse options, apply dedup/limits, send if needed."""
    category, message, dedup, error = _parse_alert_args(args)
    if error:
        return error
    if dedup is None:
        dedup = alerts.dedup

    now = time.monotonic()
    message_to_send, reason, new_message = alerts.evaluate(category, message, dedup, now)

    if message_to_send is None:
        if new_message is not None:
            alerts.commit(category, new_message, now, sent=False)
        log.debug("Alert suppressed (%s): category=%r, message=%r", reason, category, message)
        return f"ok: alert suppressed ({reason})"

    chat_ids = _bot._get_alert_targets(rpc, accid)
    if not chat_ids:
        return "error: no admin or alert chats configured"

    sent_any = False
    for chat_id in chat_ids:
        log.debug("Socket alert to channel %d: %r", chat_id, message_to_send[:80])
        try:
            rpc.send_msg(accid, chat_id, MsgData(text=message_to_send))
            sent_any = True
        except Exception as exc:
            log.warning("Failed to send socket alert to chat %d: %s", chat_id, exc)

    alerts.commit(category, new_message, now, sent=sent_any)
    if sent_any:
        return "ok: alert sent"
    return "error: failed to send alert to any chat"


def _socket_do_status(args: str, accid: int, rpc: Rpc, status_map: dict, status_state: StatusState) -> str:
    """Update status_map[key]=value and write space-joined values to selfstatus."""
    parts = args.split(None, 1)
    if len(parts) < 2:
        return "error: status command requires a key and value"
    key, value = parts
    now = time.monotonic()
    if not status_state.allow(key, now):
        log.debug("Status update throttled for key %r", key)
        return "ok: status throttled"
    status_map[key] = value
    selfstatus = " ".join(v for _, v in sorted(status_map.items()))
    log.debug("Socket status update: %s=%r -> selfstatus=%r", key, value, selfstatus)
    if _last_selfstatus.get(accid) != selfstatus:
        rpc.set_config(accid, "selfstatus", selfstatus)
        _last_selfstatus[accid] = selfstatus
    status_state.record(key, now)
    return "ok: status updated"


def _socket_do_dcmsg(args: str, accid: int, rpc: Rpc) -> str:
    """Send a message to all admin chats (test mode only)."""
    if not args:
        return "error: dcmsg requires a message"
    try:
        admin_chats = _bot._get_admin_chats(rpc, accid)
        if not admin_chats:
            return "error: no admin chats configured"
        for chat_id in admin_chats:
            rpc.send_msg(accid, chat_id, MsgData(text=args))
        return f"ok: sent to {len(admin_chats)} admin chat(s)"
    except Exception as exc:
        log.exception("Dcmsg error: %s", exc)
        return f"error: dcmsg error: {exc}"


def _socket_dispatch(
    line: str,
    accid: int,
    rpc: Rpc,
    status_map: dict,
    alerts: AlertState,
    status_state: StatusState,
) -> str:
    """Parse and dispatch a single socket line by its first word (command)."""
    cmd, _, args = line.partition(" ")
    args = args.strip()
    if cmd == "alert":
        return _socket_do_alert(args, accid, rpc, alerts)
    elif cmd == "status":
        return _socket_do_status(args, accid, rpc, status_map, status_state)
    elif cmd == "dcmsg" and _testmode:
        return _socket_do_dcmsg(args, accid, rpc)
    else:
        return f"error: unknown command {cmd!r}"


def _handle_client(
    conn: socket.socket,
    accid: int,
    rpc: Rpc,
    status_map: dict,
    alerts: AlertState,
    status_state: StatusState,
) -> None:
    """Handle a single client connection, buffering input by newline."""
    buffer = b""
    command_count = 0
    try:
        while True:
            data = conn.recv(1024)
            if not data:
                break
            buffer += data
            # Process all complete lines (ending with \n)
            while b"\n" in buffer:
                raw_line, buffer = buffer.split(b"\n", 1)
                if len(raw_line) > _MAX_LINE_BYTES:
                    log.warning("Closing socket client: line exceeds %d bytes", _MAX_LINE_BYTES)
                    conn.sendall(b"error: line too long\n")
                    return
                line = raw_line.decode(errors="replace").strip()
                if not line:
                    continue
                if command_count >= _MAX_COMMANDS_PER_CONNECTION:
                    log.warning("Closing socket client: more than %d commands", _MAX_COMMANDS_PER_CONNECTION)
                    conn.sendall(b"error: too many commands\n")
                    return
                command_count += 1
                if line == "quit":
                    conn.sendall(b"ok: goodbye\n")
                    return
                try:
                    response = _socket_dispatch(line, accid, rpc, status_map, alerts, status_state)
                    conn.sendall((response + "\n").encode())
                except Exception as exc:
                    log.exception("Error handling socket line %r: %s", line, exc)
                    conn.sendall(b"error: internal error\n")
            if len(buffer) > _MAX_LINE_BYTES:
                log.warning("Closing socket client: line exceeds %d bytes", _MAX_LINE_BYTES)
                conn.sendall(b"error: line too long\n")
                return
    except Exception as exc:
        log.debug("Client connection error: %s", exc)
    finally:
        conn.close()


def _handle_client_thread(
    conn: socket.socket,
    accid: int,
    rpc: Rpc,
    status_map: dict,
    alerts: AlertState,
    status_state: StatusState,
    semaphore: threading.Semaphore,
) -> None:
    """Run _handle_client and release the concurrency slot when finished."""
    try:
        _handle_client(conn, accid, rpc, status_map, alerts, status_state)
    finally:
        semaphore.release()


def _socket_listener_unix(
    path: str,
    accid: int,
    rpc: Rpc,
    status_map: dict,
    alerts: AlertState,
    status_state: StatusState,
) -> None:
    """Blocking loop that accepts unix socket connections and handles clients."""
    sock = None
    backoff = _SOCKET_LISTENER_BACKOFF
    try:
        while sock is None:
            try:
                sock = _create_unix_socket(path)
            except Exception as exc:
                log.exception("Socket listener setup failed; retrying in %.0fs: %s", backoff, exc)
                time.sleep(backoff)
                backoff = min(backoff * 2, _SOCKET_LISTENER_BACKOFF_MAX)
        log.info("Socket listener started on %s (unix)", path)
        semaphore = threading.Semaphore(_MAX_CONCURRENT_CONNECTIONS)

        while True:
            try:
                conn, _ = sock.accept()
                if not _peer_allowed(conn):
                    creds = _peer_credentials(conn)
                    log.warning("Rejected socket connection from disallowed peer: %s", creds)
                    conn.close()
                    continue
                if not semaphore.acquire(blocking=False):
                    log.warning("Too many concurrent socket connections; rejecting connection")
                    try:
                        conn.sendall(b"error: too many connections\n")
                    except OSError:
                        pass
                    conn.close()
                    continue
                try:
                    threading.Thread(
                        target=_handle_client_thread,
                        args=(conn, accid, rpc, status_map, alerts, status_state, semaphore),
                        daemon=True,
                    ).start()
                except Exception:
                    semaphore.release()
                    conn.close()
                    raise
            except Exception as exc:
                log.exception("Error accepting connection: %s", exc)
    finally:
        if sock is not None:
            sock.close()
        if os.path.exists(path):
            os.remove(path)


# ---------------------------------------------------------------------------
# Chat handlers
# ---------------------------------------------------------------------------


def _on_new_message(bot: Bot, accid: int, event) -> None:
    """Log received chat messages, especially to unknown chat types"""
    msg = event.msg
    if not msg.text:
        return

    if msg.chat_id in _bot._get_alert_chats(bot.rpc, accid):
        tag = "<alert>"
    elif msg.chat_id in _bot._get_admin_chats(bot.rpc, accid):
        tag = "<admin>"
    elif msg.chat_id in _bot._get_heartbeat_chats(bot.rpc, accid):
        tag = "<heartbeat>"
    else:
        log.warning("Received message from unknown chat %d, ignoring", msg.chat_id)
        return

    log.debug("Received message in chat %s %s: %r", msg.chat_id, tag, msg.text[:80])


def _reply(bot: Bot, accid: int, chat_id: int, text: str) -> None:
    """Send a chat reply, logging instead of raising if the chat is unsendable."""
    try:
        bot.rpc.send_msg(accid, chat_id, MsgData(text=text))
    except Exception as exc:
        log.warning("Could not send reply to chat %d: %s", chat_id, exc)


def _on_help(bot: Bot, accid: int, event) -> None:
    msg = event.msg
    if not _bot._is_authorized_admin(bot.rpc, accid, msg.chat_id, msg.from_id):
        _reply(bot, accid, msg.chat_id, "❌ Only admins can use /help")
        return
    bot_name = bot.rpc.get_config(accid, "displayname") or APP_NAME
    help_text = (
        f"👋 Hi! I am {bot_name}.\n\n"
        "All commands are admin-only:\n"
        "  /help       – show this\n"
        "  /ping       – check I'm alive\n"
        "  /version    – show dcagent version\n"
        "  /alert      – manage alert chat\n"
        "  /admin      – manage admin chat\n"
        "  /heartbeat  – manage heartbeat chat\n"
        "  /chats      – list managed chats\n"
        "  /leave      – leave a chat"
    )
    _reply(bot, accid, msg.chat_id, help_text)


def _on_ping(bot: Bot, accid: int, event) -> None:
    msg = event.msg
    if not _bot._is_authorized_admin(bot.rpc, accid, msg.chat_id, msg.from_id):
        _reply(bot, accid, msg.chat_id, "❌ Only admins can use /ping")
        return
    _reply(bot, accid, msg.chat_id, "Pong! 🏓")


def _on_version(bot: Bot, accid: int, event) -> None:
    """Handle /version command: show dcagent version."""
    msg = event.msg
    if not _bot._is_authorized_admin(bot.rpc, accid, msg.chat_id, msg.from_id):
        _reply(bot, accid, msg.chat_id, "❌ Only admins can use /version")
        return
    version = _bot._get_version()
    _reply(bot, accid, msg.chat_id, f"dcagent {version}")


def _finish_chat_join(
    bot: Bot,
    accid: int,
    reply_chat_id: int,
    kind: str,
    add_chat,
    chat_id: int | None,
    error: Exception | None,
) -> None:
    """Validate and record a joined chat, then reply with success or error."""
    if error is not None:
        log.error("Error joining %s chat: %s", kind, error)
        _reply(bot, accid, reply_chat_id, f"❌ Error: {error}")
        return
    try:
        _bot._ensure_group_chat_eventually(bot.rpc, accid, chat_id)
        add_chat(bot.rpc, accid, chat_id)
    except Exception as exc:
        log.exception("Error adding joined %s chat", kind)
        _reply(bot, accid, reply_chat_id, f"❌ Error: {exc}")
        return
    _reply(bot, accid, reply_chat_id, f"✓ Joined {kind} chat (chat_id={chat_id})")


def _start_chat_join(bot: Bot, accid: int, reply_chat_id: int, kind: str, invite: str, add_chat) -> None:
    """Start an async SecureJoin for a chat command and acknowledge immediately."""

    def on_done(chat_id, error):
        _finish_chat_join(bot, accid, reply_chat_id, kind, add_chat, chat_id, error)

    try:
        _bot._securejoin_async(bot.rpc, accid, invite, on_done)
    except Exception as exc:
        log.exception("Error handling /%s command", kind)
        _reply(bot, accid, reply_chat_id, f"❌ Error: {exc}")
        return
    _reply(bot, accid, reply_chat_id, f"⏳ Joining {kind} chat…")


def _on_alert(bot: Bot, accid: int, event) -> None:
    msg = event.msg
    # Check sender roster and configured admin-chat origin
    if not _bot._is_authorized_admin(bot.rpc, accid, msg.chat_id, msg.from_id):
        _reply(bot, accid, msg.chat_id, "❌ Only admins can use /alert")
        return

    # Extract invite from message text if provided
    # Format: "/alert [<invite>]"
    parts = msg.text.strip().split(None, 1)
    invite = parts[1] if len(parts) > 1 else None

    try:
        if not invite:
            # Generate and send alert chat invite
            chatid = _bot._get_or_create_alert_chat(bot.rpc, accid)
            qr_code = bot.rpc.get_chat_securejoin_qr_code(accid, chatid)
            _reply(bot, accid, msg.chat_id, f"Alert chat invite:\n{qr_code}")
        else:
            # Join alert chat from invite
            _start_chat_join(bot, accid, msg.chat_id, "alert", invite, _bot._add_alert_chat)
    except Exception as e:
        log.exception("Error handling /alert command")
        _reply(bot, accid, msg.chat_id, f"❌ Error: {e}")


def _on_admin(bot: Bot, accid: int, event) -> None:
    msg = event.msg
    # Check sender roster and configured admin-chat origin
    if not _bot._is_authorized_admin(bot.rpc, accid, msg.chat_id, msg.from_id):
        _reply(bot, accid, msg.chat_id, "❌ Only admins can use /admin")
        return

    # Extract invite from message text if provided
    # Format: "/admin [<invite>]"
    parts = msg.text.strip().split(None, 1)
    invite = parts[1] if len(parts) > 1 else None

    try:
        if not invite:
            # Generate and send admin chat invite
            chatid = _bot._get_or_create_admin_chat(bot.rpc, accid)
            qr_code = bot.rpc.get_chat_securejoin_qr_code(accid, chatid)
            _reply(bot, accid, msg.chat_id, f"Admin chat invite:\n{qr_code}")
        else:
            # Join admin chat from invite
            _start_chat_join(bot, accid, msg.chat_id, "admin", invite, _bot._add_admin_chat)
    except Exception as e:
        log.exception("Error handling /admin command")
        _reply(bot, accid, msg.chat_id, f"❌ Error: {e}")


def _on_chats(bot: Bot, accid: int, event) -> None:
    msg = event.msg
    if not _bot._is_authorized_admin(bot.rpc, accid, msg.chat_id, msg.from_id):
        _reply(bot, accid, msg.chat_id, "❌ Only admins can use /chats")
        return

    _bot._refresh_admin_roster(bot.rpc, accid, force=True)

    def chat_label(chat_id: int) -> str:
        try:
            full = bot.rpc.get_full_chat_by_id(accid, chat_id)
            name = getattr(full, "name", None)
            if name:
                return f"{name} (chat_id={chat_id})"
        except Exception:
            pass
        return f"chat_id={chat_id}"

    admin_chats = _bot._get_admin_chats(bot.rpc, accid)
    alert_chats = _bot._get_alert_chats(bot.rpc, accid)
    heartbeat_chats = _bot._get_heartbeat_chats(bot.rpc, accid)

    lines = ["Managed chats:"]
    if admin_chats:
        lines.append("Admin:")
        for cid in admin_chats:
            lines.append(f"  {chat_label(cid)}")
    if alert_chats:
        lines.append("Alert:")
        for cid in alert_chats:
            lines.append(f"  {chat_label(cid)}")
    if heartbeat_chats:
        lines.append("Heartbeat:")
        for cid in heartbeat_chats:
            lines.append(f"  {chat_label(cid)}")
    if not admin_chats and not alert_chats and not heartbeat_chats:
        lines.append("(none)")

    roster = _bot._get_admin_roster(bot.rpc, accid)
    # Resolve roster contact IDs to display names.
    lines.append("Admins:")
    if roster:
        for cid in sorted(roster):
            try:
                contact = bot.rpc.get_contact(accid, cid)
                display = getattr(contact, "display_name", None) or getattr(contact, "name", None) or str(cid)
                display = " ".join(str(display).split())[:64]
                addr = _bot._normalize_addr(getattr(contact, "address", "") or "")
                handle = f" <{addr}>" if addr else ""
                lines.append(f"  {display}{handle}")
            except Exception:
                lines.append(f"  {cid}")
    else:
        lines.append("  (none)")

    _reply(bot, accid, msg.chat_id, "\n".join(lines))


def _on_admin_roster_change(bot: Bot, accid: int, event) -> None:
    _bot._invalidate_admin_roster(accid)


def _on_heartbeat(bot: Bot, accid: int, event) -> None:
    msg = event.msg
    if not _bot._is_authorized_admin(bot.rpc, accid, msg.chat_id, msg.from_id):
        _reply(bot, accid, msg.chat_id, "❌ Only admins can use /heartbeat")
        return

    # Format: "/heartbeat [<invite>]"
    parts = msg.text.strip().split(None, 1)
    invite = parts[1] if len(parts) > 1 else None

    try:
        if not invite:
            # Generate and send heartbeat chat invite
            chatid = _bot._get_or_create_heartbeat_chat(bot.rpc, accid)
            qr_code = bot.rpc.get_chat_securejoin_qr_code(accid, chatid)
            _reply(bot, accid, msg.chat_id, f"Heartbeat chat invite:\n{qr_code}")
        else:
            # Join heartbeat chat from invite
            _start_chat_join(bot, accid, msg.chat_id, "heartbeat", invite, _bot._add_heartbeat_chat)
    except Exception as e:
        log.exception("Error handling /heartbeat command")
        _reply(bot, accid, msg.chat_id, f"❌ Error: {e}")


def _on_leave(bot: Bot, accid: int, event) -> None:
    msg = event.msg
    # Check sender roster and configured admin-chat origin
    if not _bot._is_authorized_admin(bot.rpc, accid, msg.chat_id, msg.from_id):
        _reply(bot, accid, msg.chat_id, "❌ Only admins can use /leave")
        return

    # Extract chat_id from message text
    # Format: "/leave <chatid>"
    parts = msg.text.strip().split(None, 1)
    if len(parts) < 2:
        _reply(bot, accid, msg.chat_id, "Usage: /leave <chatid>")
        return

    try:
        chat_id = int(parts[1])
    except ValueError:
        _reply(bot, accid, msg.chat_id, "❌ Invalid chat ID")
        return

    try:
        # Remove from admin/alert lists
        admin_chats = _bot._get_admin_chats(bot.rpc, accid)
        alert_chats = _bot._get_alert_chats(bot.rpc, accid)

        if chat_id in admin_chats:
            admin_chats.remove(chat_id)
            bot.rpc.set_config(accid, "ui.admin_chats", ",".join(str(c) for c in admin_chats))
        if chat_id in alert_chats:
            alert_chats.remove(chat_id)
            bot.rpc.set_config(accid, "ui.alert_chats", ",".join(str(c) for c in alert_chats))
        heartbeat_chats = _bot._get_heartbeat_chats(bot.rpc, accid)
        if chat_id in heartbeat_chats:
            heartbeat_chats.remove(chat_id)
            bot.rpc.set_config(accid, "ui.heartbeat_chats", ",".join(str(c) for c in heartbeat_chats))

        _bot._invalidate_chat_cache(accid)
        _bot._invalidate_admin_roster(accid)
        try:
            _bot._refresh_admin_roster(bot.rpc, accid, force=True)
        except Exception as exc:
            log.warning("Admin roster refresh after /leave failed: %s", exc)

        # Leave the chat
        bot.rpc.remove_contact_from_chat(accid, chat_id, SpecialContactId.SELF)
        _reply(bot, accid, msg.chat_id, f"✓ Left chat {chat_id}")
    except Exception as e:
        log.exception("Error handling /leave command")
        _reply(bot, accid, msg.chat_id, f"❌ Error: {e}")


# ---------------------------------------------------------------------------
# Full run_bot — overrides the default in bot.py
# ---------------------------------------------------------------------------


def _report_config(
    addrs: list,
    listen_socket: str,
    heartbeat_interval: int,
    heartbeat_enabled: bool,
    testmode: bool,
) -> None:
    """Log active configuration at INFO level on startup."""
    log.info("Listening at: %s", ", ".join(addrs))
    if heartbeat_enabled:
        log.info("Heartbeat interval: %ds", heartbeat_interval)
    else:
        log.info("Heartbeat disabled: no heartbeat chat configured")
    log.info("Socket listener: %s", listen_socket if listen_socket else "disabled")
    if testmode:
        log.warning("Test mode enabled (dcmsg socket command active)")


def run_bot(
    rpc: Rpc,
    accid: int,
    listen_socket: str = "",
    heartbeat_interval: int = 60,
    testmode: bool = False,
) -> None:
    """Full implementation: message handlers + optional socket listener + heartbeat."""
    global _testmode
    _testmode = testmode

    addrs = get_addrs(rpc, accid)
    our_addr = addrs[0] if addrs else ""

    admin_chats = _bot._get_admin_chats(rpc, accid)
    alert_chats = _bot._get_alert_chats(rpc, accid)
    heartbeat_chats = _bot._get_heartbeat_chats(rpc, accid)
    if not admin_chats:
        log.warning("no admin chat registered; use `dcagent admin` to join an admin chat")
    if not admin_chats and not alert_chats:
        raise AgentError("no admin or alert chat registered; use `dcagent admin` or `dcagent alert` to join a chat")

    _report_config(addrs, listen_socket, heartbeat_interval, bool(heartbeat_chats), testmode)

    try:
        _bot._refresh_admin_roster(rpc, accid, force=True)
    except Exception as exc:
        log.warning("Initial admin roster refresh failed: %s", exc)

    hb_state = _heartbeat.HeartbeatState(interval=heartbeat_interval)

    hooks = [
        (_on_new_message, events.NewMessage(is_bot=None)),
        (_on_help, events.NewMessage(command="/help")),
        (_on_ping, events.NewMessage(command="/ping")),
        (_on_version, events.NewMessage(command="/version")),
        (_on_alert, events.NewMessage(command="/alert")),
        (_on_admin, events.NewMessage(command="/admin")),
        (_on_heartbeat, events.NewMessage(command="/heartbeat")),
        (_on_chats, events.NewMessage(command="/chats")),
        (_on_leave, events.NewMessage(command="/leave")),
        (_on_admin_roster_change, events.RawEvent(types=[EventType.CHAT_MODIFIED, EventType.CONTACTS_CHANGED])),
        (
            _bot._on_securejoin_progress,
            events.RawEvent(types=[EventType.SECUREJOIN_JOINER_PROGRESS]),
        ),
        (hb_state.make_handler(), events.NewMessage(is_bot=None)),
    ]
    bot = Bot(rpc, hooks, logger=log)

    status_map: dict[str, str] = {}
    alerts = AlertState()
    status_state = StatusState()

    if listen_socket:
        threading.Thread(
            target=_socket_listener_unix,
            args=(listen_socket, accid, rpc, status_map, alerts, status_state),
            name="socket-unix",
            daemon=True,
        ).start()

    bot_name = rpc.get_config(accid, "displayname") or APP_NAME
    if heartbeat_chats:
        hb_state.start(rpc, accid, f"{our_addr}({bot_name})")

    # Send startup message to alert chats (or the first admin chat as fallback)
    chat_ids = _bot._get_alert_targets(rpc, accid)
    if chat_ids:
        startup_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        startup_msg = f"{bot_name} started at {startup_time}"
        for chat_id in chat_ids:
            rpc.send_msg(accid, chat_id, MsgData(text=startup_msg))

    try:
        while True:
            try:
                bot.run_forever(accid)
            except KeyboardInterrupt:
                return
            except Exception as exc:
                log.exception("Event loop error: %s", exc)
                time.sleep(5)
    finally:
        if listen_socket and os.path.exists(listen_socket):
            try:
                os.remove(listen_socket)
            except OSError:
                pass


# Patch the default run_bot in bot.py with this full implementation.
_bot.run_bot = run_bot


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """Entry point: patches run_bot, then runs the standard CLI."""
    # When running from a self-contained .pyz (shiv), deltachat-rpc-server is
    # bundled inside the extraction directory but not on PATH. Skip if already
    # findable; otherwise locate it via importlib.resources (the stdlib way to
    # find data files inside an installed package).
    import shutil

    if not shutil.which("deltachat-rpc-server"):
        try:
            import importlib.resources

            rpc_dir = str(importlib.resources.files("deltachat_rpc_server"))
            os.environ["PATH"] = rpc_dir + os.pathsep + os.environ.get("PATH", "")
        except (ImportError, TypeError):
            pass

    _bot.main()
