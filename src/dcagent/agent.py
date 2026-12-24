"""
dcagent agent — chat handlers, socket listener, and full run_bot() implementation.

Importing this module patches dcagent.bot.run_bot with the full implementation
(message handlers + socket listener). The entry point is main() which does that
patch then delegates to bot.main().

To use dcagent without the agent layer (bare event loop), run bot.main() directly.
"""

import logging
import os
import socket
import stat
import struct
import threading
import time
from datetime import datetime

from deltachat2 import Bot, MsgData, Rpc, events

import dcagent.bot as _bot
import dcagent.heartbeat as _heartbeat
from dcagent.bot import APP_NAME, get_addrs

log = logging.getLogger(__name__)

# Module-level flag for test mode (set by run_bot)
_testmode = False

# Last selfstatus value written per account, to skip redundant config writes.
_last_selfstatus: dict[int, str] = {}

# Socket listener limits
_MAX_CONCURRENT_CONNECTIONS = 16
_MAX_LINE_BYTES = 4096
_MAX_COMMANDS_PER_CONNECTION = 64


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


def _handle_alert_state(category: str, message: str, alert_map: dict[str, str]) -> str | None:
    """
    Determine if alert should be sent based on state transition.

    Returns formatted message to send (or None if nothing to send).
    Does NOT update alert_map - caller must do that after sending.

    Logic:
    - category "": always send (bypass deduplication)
    - message != previous: send new message
    - message == "" and previous != "": send recovery message
    - otherwise: send nothing
    """
    if category == "":
        return message

    prev_message = alert_map.get(category, "")

    if message != prev_message:
        if message == "" and prev_message != "":
            return f"{category}: recovered (was: {prev_message})"
        elif message != "":
            return f"{category}: {message}"

    return None


def _socket_do_alert(args: str, accid: int, rpc: Rpc, alert_map: dict[str, str]) -> str:
    """Handle alert command: parse category and message, apply state logic, send if needed."""
    parts = args.split(None, 1)
    if len(parts) < 1:
        return "error: alert command requires category"

    category = parts[0]
    message = parts[1] if len(parts) > 1 else ""

    message_to_send = _handle_alert_state(category, message, alert_map)

    if message_to_send is None:
        log.debug("Alert suppressed (no state change): category=%r, message=%r", category, message)
        return "ok: alert suppressed (no state change)"

    chat_ids = _bot._get_alert_chats(rpc, accid)
    if not chat_ids:
        return "error: no alert chats configured"

    for chat_id in chat_ids:
        log.debug("Socket alert to channel %d: %r", chat_id, message_to_send[:80])
        rpc.send_msg(accid, chat_id, MsgData(text=message_to_send))

    alert_map[category] = message
    return "ok: alert sent"


def _socket_do_status(args: str, accid: int, rpc: Rpc, status_map: dict) -> str:
    """Update status_map[key]=value and write space-joined values to selfstatus."""
    parts = args.split(None, 1)
    if len(parts) < 2:
        return "error: status command requires a key and value"
    key, value = parts
    status_map[key] = value
    selfstatus = " ".join(v for _, v in sorted(status_map.items()))
    log.debug("Socket status update: %s=%r -> selfstatus=%r", key, value, selfstatus)
    if _last_selfstatus.get(accid) != selfstatus:
        rpc.set_config(accid, "selfstatus", selfstatus)
        _last_selfstatus[accid] = selfstatus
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


def _socket_dispatch(line: str, accid: int, rpc: Rpc, status_map: dict, alert_map: dict) -> str:
    """Parse and dispatch a single socket line by its first word (command)."""
    cmd, _, args = line.partition(" ")
    args = args.strip()
    if cmd == "alert":
        return _socket_do_alert(args, accid, rpc, alert_map)
    elif cmd == "status":
        return _socket_do_status(args, accid, rpc, status_map)
    elif cmd == "dcmsg" and _testmode:
        return _socket_do_dcmsg(args, accid, rpc)
    else:
        return f"error: unknown command {cmd!r}"


def _handle_client(conn: socket.socket, accid: int, rpc: Rpc, status_map: dict, alert_map: dict) -> None:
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
                    response = _socket_dispatch(line, accid, rpc, status_map, alert_map)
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
    alert_map: dict,
    semaphore: threading.Semaphore,
) -> None:
    """Run _handle_client and release the concurrency slot when finished."""
    try:
        _handle_client(conn, accid, rpc, status_map, alert_map)
    finally:
        semaphore.release()


def _socket_listener_unix(path: str, accid: int, rpc: Rpc, status_map: dict, alert_map: dict) -> None:
    """Blocking loop that accepts unix socket connections and handles clients."""
    _ensure_unix_socket(path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(path)
    # Owner and group (the bot's primary group, i.e. dcagent in the packaged
    # service) may read/write; others have no access.
    os.chmod(path, 0o660)
    sock.listen(5)
    log.info("Socket listener started on %s (unix)", path)
    semaphore = threading.Semaphore(_MAX_CONCURRENT_CONNECTIONS)

    try:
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
                        args=(conn, accid, rpc, status_map, alert_map, semaphore),
                        daemon=True,
                    ).start()
                except Exception:
                    semaphore.release()
                    conn.close()
                    raise
            except Exception as exc:
                log.exception("Error accepting connection: %s", exc)
    finally:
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
        log.warn("Received message from unknown chat %d, ignoring", msg.chat_id)
        return

    log.debug("Received message in chat %s %s: %r", msg.chat_id, tag, msg.text[:80])


def _on_help(bot: Bot, accid: int, event) -> None:
    msg = event.msg
    if msg.chat_id not in _bot._get_admin_chats(bot.rpc, accid):
        bot.rpc.send_msg(accid, msg.chat_id, MsgData(text="❌ Only admins can use /help"))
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
    bot.rpc.send_msg(accid, msg.chat_id, MsgData(text=help_text))


def _on_ping(bot: Bot, accid: int, event) -> None:
    msg = event.msg
    if msg.chat_id not in _bot._get_admin_chats(bot.rpc, accid):
        bot.rpc.send_msg(accid, msg.chat_id, MsgData(text="❌ Only admins can use /ping"))
        return
    bot.rpc.send_msg(accid, msg.chat_id, MsgData(text="Pong! 🏓"))


def _on_version(bot: Bot, accid: int, event) -> None:
    """Handle /version command: show dcagent version."""
    msg = event.msg
    if msg.chat_id not in _bot._get_admin_chats(bot.rpc, accid):
        bot.rpc.send_msg(accid, msg.chat_id, MsgData(text="❌ Only admins can use /version"))
        return
    version = _bot._get_version()
    bot.rpc.send_msg(accid, msg.chat_id, MsgData(text=f"dcagent {version}"))


def _on_alert(bot: Bot, accid: int, event) -> None:
    msg = event.msg
    # Check if sender is in admin chat
    if msg.chat_id not in _bot._get_admin_chats(bot.rpc, accid):
        bot.rpc.send_msg(accid, msg.chat_id, MsgData(text="❌ Only admins can use /alert"))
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
            bot.rpc.send_msg(accid, msg.chat_id, MsgData(text=f"Alert chat invite:\n{qr_code}"))
        else:
            # Join alert chat from invite
            chat_id = _bot._securejoin(bot.rpc, accid, invite)
            _bot._add_alert_chat(bot.rpc, accid, chat_id)
            bot.rpc.send_msg(accid, msg.chat_id, MsgData(text=f"✓ Joined alert chat (chat_id={chat_id})"))
    except Exception as e:
        log.exception("Error handling /alert command")
        bot.rpc.send_msg(accid, msg.chat_id, MsgData(text=f"❌ Error: {e}"))


def _on_admin(bot: Bot, accid: int, event) -> None:
    msg = event.msg
    # Check if sender is in admin chat
    if msg.chat_id not in _bot._get_admin_chats(bot.rpc, accid):
        bot.rpc.send_msg(accid, msg.chat_id, MsgData(text="❌ Only admins can use /admin"))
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
            bot.rpc.send_msg(accid, msg.chat_id, MsgData(text=f"Admin chat invite:\n{qr_code}"))
        else:
            # Join admin chat from invite
            chat_id = _bot._securejoin(bot.rpc, accid, invite)
            _bot._add_admin_chat(bot.rpc, accid, chat_id)
            bot.rpc.send_msg(accid, msg.chat_id, MsgData(text=f"✓ Joined admin chat (chat_id={chat_id})"))
    except Exception as e:
        log.exception("Error handling /admin command")
        bot.rpc.send_msg(accid, msg.chat_id, MsgData(text=f"❌ Error: {e}"))


def _on_chats(bot: Bot, accid: int, event) -> None:
    msg = event.msg
    # Check if sender is in admin chat
    if msg.chat_id not in _bot._get_admin_chats(bot.rpc, accid):
        bot.rpc.send_msg(accid, msg.chat_id, MsgData(text="❌ Only admins can use /chats"))
        return

    admin_chats = _bot._get_admin_chats(bot.rpc, accid)
    alert_chats = _bot._get_alert_chats(bot.rpc, accid)
    heartbeat_chats = _bot._get_heartbeat_chats(bot.rpc, accid)

    lines = ["Managed chats:"]
    if admin_chats:
        lines.append("Admin:")
        for cid in admin_chats:
            lines.append(f"  {cid}")
    if alert_chats:
        lines.append("Alert:")
        for cid in alert_chats:
            lines.append(f"  {cid}")
    if heartbeat_chats:
        lines.append("Heartbeat:")
        for cid in heartbeat_chats:
            lines.append(f"  {cid}")
    if not admin_chats and not alert_chats and not heartbeat_chats:
        lines.append("(none)")

    bot.rpc.send_msg(accid, msg.chat_id, MsgData(text="\n".join(lines)))


def _on_heartbeat(bot: Bot, accid: int, event) -> None:
    msg = event.msg
    if msg.chat_id not in _bot._get_admin_chats(bot.rpc, accid):
        bot.rpc.send_msg(accid, msg.chat_id, MsgData(text="❌ Only admins can use /heartbeat"))
        return

    # Format: "/heartbeat [<invite>]"
    parts = msg.text.strip().split(None, 1)
    invite = parts[1] if len(parts) > 1 else None

    try:
        if not invite:
            # Generate and send heartbeat chat invite
            chatid = _bot._get_or_create_heartbeat_chat(bot.rpc, accid)
            qr_code = bot.rpc.get_chat_securejoin_qr_code(accid, chatid)
            bot.rpc.send_msg(accid, msg.chat_id, MsgData(text=f"Heartbeat chat invite:\n{qr_code}"))
        else:
            # Join heartbeat chat from invite
            chat_id = _bot._securejoin(bot.rpc, accid, invite)
            _bot._add_heartbeat_chat(bot.rpc, accid, chat_id)
            bot.rpc.send_msg(accid, msg.chat_id, MsgData(text=f"✓ Joined heartbeat chat (chat_id={chat_id})"))
    except Exception as e:
        log.exception("Error handling /heartbeat command")
        bot.rpc.send_msg(accid, msg.chat_id, MsgData(text=f"❌ Error: {e}"))


def _on_leave(bot: Bot, accid: int, event) -> None:
    msg = event.msg
    # Check if sender is in admin chat
    if msg.chat_id not in _bot._get_admin_chats(bot.rpc, accid):
        bot.rpc.send_msg(accid, msg.chat_id, MsgData(text="❌ Only admins can use /leave"))
        return

    # Extract chat_id from message text
    # Format: "/leave <chatid>"
    parts = msg.text.strip().split(None, 1)
    if len(parts) < 2:
        bot.rpc.send_msg(accid, msg.chat_id, MsgData(text="Usage: /leave <chatid>"))
        return

    try:
        chat_id = int(parts[1])
    except ValueError:
        bot.rpc.send_msg(accid, msg.chat_id, MsgData(text="❌ Invalid chat ID"))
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

        _bot._invalidate_chat_cache(accid)

        # Leave the chat
        bot.rpc.remove_contact_from_chat(accid, chat_id, 1)  # 1 is self contact id
        bot.rpc.send_msg(accid, msg.chat_id, MsgData(text=f"✓ Left chat {chat_id}"))
    except Exception as e:
        log.exception("Error handling /leave command")
        bot.rpc.send_msg(accid, msg.chat_id, MsgData(text=f"❌ Error: {e}"))


# ---------------------------------------------------------------------------
# Full run_bot — overrides the default in bot.py
# ---------------------------------------------------------------------------


def _report_config(
    addrs: list,
    listen_socket: str,
    heartbeat_interval: int,
    testmode: bool,
) -> None:
    """Log active configuration at INFO level on startup."""
    log.info("Listening at: %s", ", ".join(addrs))
    log.info("Heartbeat interval: %ds", heartbeat_interval)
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
    _report_config(addrs, listen_socket, heartbeat_interval, testmode)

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
        (hb_state.make_handler(), events.NewMessage(is_bot=None)),
    ]
    bot = Bot(rpc, hooks, logger=log)

    status_map: dict[str, str] = {}
    alert_map: dict[str, str] = {}

    if listen_socket:
        threading.Thread(
            target=_socket_listener_unix,
            args=(listen_socket, accid, rpc, status_map, alert_map),
            name="socket-unix",
            daemon=True,
        ).start()

    bot_name = rpc.get_config(accid, "displayname") or APP_NAME
    hb_state.start(rpc, accid, f"{our_addr}({bot_name})")

    # Send startup message to alert chats
    chat_ids = _bot._get_alert_chats(rpc, accid)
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
